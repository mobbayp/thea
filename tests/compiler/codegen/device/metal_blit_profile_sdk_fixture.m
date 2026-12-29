// Real blits, deterministic GPU gates and retained command timing snapshots.
#import <Foundation/Foundation.h>
#include <assert.h>
#include <unistd.h>
#ifndef THEA_COMPUTE_SOURCE
#error THEA_COMPUTE_SOURCE must name the tested SDK source
#endif
#include THEA_COMPUTE_SOURCE

// Forward all encoding to a real command, then reject only its commit.
@interface TheaRejectedBlitCommand : NSObject
@property(strong) id<MTLCommandBuffer> actual;
@end
@implementation TheaRejectedBlitCommand
- (id)forwardingTargetForSelector:(SEL)selector { (void)selector; return self.actual; }
- (void)commit { [NSException raise:@"TheaRejectedBlit" format:@"synthetic blit commit rejection"]; }
@end
@interface TheaRejectedBlitQueue : NSObject
@property(strong) id<MTLCommandQueue> actual;
@end
@implementation TheaRejectedBlitQueue
- (id)commandBuffer {
  TheaRejectedBlitCommand *command = [TheaRejectedBlitCommand new];
  command.actual = [self.actual commandBuffer]; return command;
}
@end

static unsigned checks;
static NSData *request(NSString *header, NSData *tail, BOOL failure) {
  NSMutableData *bytes = [[header dataUsingEncoding:NSASCIIStringEncoding] mutableCopy];
  if (tail) [bytes appendData:tail];
  void *response = NULL; size_t size = 0;
  int status = thea_metal_compute(bytes.bytes, bytes.length, &response, &size);
  assert(response);
  NSData *reply = [NSData dataWithBytes:response length:size]; free(response);
  if ((status != 0) != failure) {
    fprintf(stderr, "unexpected status for %s: %.*s\n", header.UTF8String, (int)size, (const char *)reply.bytes);
    abort();
  }
  ++checks; return reply;
}
static uint64_t number(NSString *header, NSData *tail) {
  NSData *reply = request(header, tail, NO);
  return strtoull([[NSString alloc] initWithData:reply encoding:NSASCIIStringEncoding].UTF8String, NULL, 10);
}
static void close_handle(uint64_t token) { request([NSString stringWithFormat:@"release\n%llu\n\n", token], nil, NO); }
static void wait_command(uint64_t token, BOOL fail) { request([NSString stringWithFormat:@"command_wait\n%llu\n\n", token], nil, fail); }
static NSDictionary *profile(uint64_t token) {
  NSData *data = request([NSString stringWithFormat:@"command_profile\n%llu\n\n", token], nil, NO);
  NSDictionary *value = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
  assert(value && [value[@"version"] isEqual:@1] && [value[@"command"] unsignedLongLongValue] == token);
  ++checks; return value;
}
static uint64_t fill(uint64_t q, uint64_t b, unsigned offset, unsigned count, unsigned value, uint64_t dep) {
  return number([NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n%u\n%u\n%u\n%u\n%@\n",
    q, b, offset, count, value, dep ? 1 : 0, dep ? [NSString stringWithFormat:@"%llu\n", dep] : @""], nil);
}
static uint64_t copy(uint64_t q, uint64_t a, unsigned ao, uint64_t b, unsigned bo, unsigned count, uint64_t dep) {
  return number([NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n%u\n%llu\n%u\n%u\n%u\n%@\n",
    q, a, ao, b, bo, count, dep ? 1 : 0, dep ? [NSString stringWithFormat:@"%llu\n", dep] : @""], nil);
}
static NSData *download(uint64_t b, unsigned count) { return request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n%u\n\n", b, count], nil, NO); }

static uint64_t gate_command(uint64_t q, uint64_t b, id<MTLSharedEvent> gate, BOOL fail) {
  TheaComputeContext *context = thea_compute_context();
  [context.lock lock];
  TheaComputeResource *queue = context.handles[@(q)], *buffer = context.handles[@(b)];
  TheaComputeResource *command = [TheaComputeResource new];
  command.kind = THEA_COMMAND; command.queue_token = q;
  command.command = [queue.queue commandBuffer]; command.event = [context.device newEvent];
  command.failure_flag = [context.device newBufferWithLength:4 options:MTLResourceStorageModeShared];
  assert(command.command && command.event && command.failure_flag);
  *(uint32_t *)command.failure_flag.contents = fail ? 1 : 0;
  [command.command encodeWaitForEvent:gate value:1];
  [command.command encodeSignalEvent:command.event value:1];
  NSString *error = nil; assert(thea_compute_register(context, command, &error) && !error);
  command.dependencies = @[]; command.ancestors = [NSSet set]; command.resources = @[queue, buffer];
  thea_compute_profile_setup(command, @"gate", @"", @[]);
  [buffer.users addObject:@(command.token)]; context.inflight[@(command.token)] = command;
  queue.last_command = command; context.submissions++;
  __weak TheaComputeResource *weak_command = command;
  [command.command addCompletedHandler:^(id<MTLCommandBuffer> completed) {
    (void)completed; TheaComputeResource *value = weak_command;
    if (!value) return;
    [context.lock lock]; thea_compute_finish(context, value); [context.lock unlock];
  }];
  [command.command commit];
  uint64_t token = command.token;
  [context.lock unlock]; return token;
}

static void data_controls(void) {
  uint64_t q1 = number(@"queue_new\n\n", nil), q2 = number(@"queue_new\n\n", nil);
  for (unsigned iteration = 0; iteration < 32; ++iteration) {
    uint8_t initial[256], expected[256];
    for (unsigned i = 0; i < 256; ++i) initial[i] = (uint8_t)(i * 17 + iteration);
    memcpy(expected, initial, 256);
    uint64_t a = number(@"buffer_new\nu8\n256\n\n", [NSData dataWithBytes:initial length:256]);
    uint64_t b = number(@"buffer_new\nu8\n256\n\n", [NSData dataWithBytes:initial length:256]);
    unsigned offset = (iteration % 8) * 4, count = (iteration % 16 + 1) * 4;
    uint64_t filled = fill(q1, a, offset, count, iteration, 0);
    uint64_t copied = copy(q2, a, offset, b, 64, count, filled);
    wait_command(copied, NO);
    memset(expected + 64, iteration, count);
    assert([download(b, 256) isEqualToData:[NSData dataWithBytes:expected length:256]]); ++checks;
    NSDictionary *value = profile(copied);
    assert([value[@"operation"] isEqual:@"copy"] && [value[@"complete"] boolValue] && ![value[@"failed"] boolValue]); ++checks;
    assert([value[@"dependencies"] isEqual:@[@(filled)]]); ++checks;
    uint64_t start = [value[@"gpu_start_ns"] unsignedLongLongValue], end = [value[@"gpu_end_ns"] unsignedLongLongValue];
    assert(start && end >= start && [value[@"elapsed_ns"] unsignedLongLongValue] <= end - start + 1); ++checks;
    assert([value[@"driver_start_ns"] unsignedLongLongValue] && [value[@"driver_end_ns"] unsignedLongLongValue] >= [value[@"driver_start_ns"] unsignedLongLongValue]); ++checks;
    close_handle(filled); close_handle(copied); close_handle(a); close_handle(b);
  }
  // Same buffer is legal for disjoint ranges, including adjacent halves.
  uint8_t bytes[64]; for (unsigned i = 0; i < 64; ++i) bytes[i] = (uint8_t)i;
  uint64_t b = number(@"buffer_new\nu8\n64\n\n", [NSData dataWithBytes:bytes length:64]);
  uint64_t command = copy(q1, b, 0, b, 32, 32, 0); wait_command(command, NO);
  memcpy(bytes + 32, bytes, 32);
  assert([download(b, 64) isEqualToData:[NSData dataWithBytes:bytes length:64]]); ++checks;
  close_handle(command); close_handle(b); close_handle(q1); close_handle(q2);
}

static void format_and_commit_controls(void) {
  TheaComputeContext *context = thea_compute_context();
  uint64_t q = number(@"queue_new\n\n", nil);
  uint8_t bytes[64]; for (unsigned i = 0; i < 64; ++i) bytes[i] = (uint8_t)(i * 3);
  uint64_t a = number(@"buffer_new\nu8\n64\n\n", [NSData dataWithBytes:bytes length:64]);
  uint64_t b = number(@"buffer_new\nf32\n16\n\n", nil);
  uint64_t copied = copy(q, a, 0, b, 0, 64, 0); wait_command(copied, NO);
  assert([download(b, 16) isEqualToData:[NSData dataWithBytes:bytes length:64]]); ++checks;
  NSString *info = [[NSString alloc] initWithData:request([NSString stringWithFormat:@"buffer_info\n%llu\n\n", b], nil, NO) encoding:NSUTF8StringEncoding];
  assert([info containsString:@"format=7\nelements=16\nbytes=64\n"]); ++checks;
  close_handle(copied);
  TheaComputeResource *queue = context.handles[@(q)];
  id<MTLCommandQueue> actual = queue.queue;
  TheaRejectedBlitQueue *rejected = [TheaRejectedBlitQueue new]; rejected.actual = actual;
  queue.queue = (id<MTLCommandQueue>)(id)rejected;
  uint64_t submissions = context.submissions;
  for (BOOL is_copy = NO; ; is_copy = YES) {
    NSString *header = is_copy
      ? [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n0\n%llu\n0\n64\n0\n\n", q, a, b]
      : [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n64\n77\n0\n\n", q, b];
    NSData *error = request(header, nil, YES);
    NSString *message = [[NSString alloc] initWithData:error encoding:NSUTF8StringEncoding];
    assert([message containsString:@"synthetic blit commit rejection"]); ++checks;
    assert(context.inflight.count == 0 && context.handles.count == 3 && context.submissions == submissions); ++checks;
    assert(!context.handles[@(a)].users.count && !context.handles[@(b)].users.count && !queue.last_command); ++checks;
    assert([download(b, 16) isEqualToData:[NSData dataWithBytes:bytes length:64]]); ++checks;
    if (is_copy) break;
  }
  queue.queue = actual;
  uint64_t filled = fill(q, b, 0, 64, 0xab, 0); wait_command(filled, NO);
  memset(bytes, 0xab, 64);
  assert([download(b, 16) isEqualToData:[NSData dataWithBytes:bytes length:64]]); ++checks;
  close_handle(filled); close_handle(a); close_handle(b); close_handle(q);
}

static void rejection_controls(void) {
  uint64_t q = number(@"queue_new\n\n", nil), a = number(@"buffer_new\nu8\n64\n\n", nil);
  NSArray *headers = @[
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n0\n0\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n1\n4\n0\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n3\n0\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n64\n4\n0\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n4\n256\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n-1\n4\n0\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n9223372036854775807\n4\n0\n0\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n4\n0\n65\n\n", q, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n4\n0\n1\n%llu\n\n", q, a, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n4\n0\n0\nextra\n\n", q, a],
    [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n0\n%llu\n0\n4\n0\n\n", q, a, a],
    [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n0\n%llu\n4\n8\n0\n\n", q, a, a],
    [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n0\n%llu\n64\n4\n0\n\n", q, a, a],
    [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n64\n%llu\n0\n4\n0\n\n", q, a, a],
    [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n0\n%llu\n32\n9223372036854775807\n0\n\n", q, a, a],
    [NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n4\n0\n0\n\n", a, a]
  ];
  uint64_t submissions = thea_compute_context().submissions;
  for (NSString *header in headers) request(header, nil, YES);
  assert(thea_compute_context().submissions == submissions); ++checks;
  const uint8_t zeros[64] = {0}; assert([download(a, 64) isEqualToData:[NSData dataWithBytes:zeros length:64]]); ++checks;
  close_handle(a); request([headers firstObject], nil, YES); close_handle(q);
}

static void pending_and_failure(BOOL fail) {
  __weak TheaComputeResource *weak_a = nil;
  __weak TheaComputeResource *weak_filled = nil;
  __weak TheaComputeResource *weak_queue = nil;
  @autoreleasepool {
  TheaComputeContext *context = thea_compute_context();
  uint64_t q1 = number(@"queue_new\n\n", nil), q2 = number(@"queue_new\n\n", nil), q3 = number(@"queue_new\n\n", nil);
  uint64_t a = number(@"buffer_new\nu8\n64\n\n", nil), b = number(@"buffer_new\nu8\n64\n\n", nil);
  id<MTLSharedEvent> gate = [context.device newSharedEvent]; assert(gate);
  uint64_t producer = gate_command(q1, a, gate, fail);
  uint64_t filled = fill(q1, a, 0, 64, 42, 0);
  // An implicit predecessor is carried through the explicit second-queue edge.
  NSDictionary *pending = profile(filled);
  assert(![pending[@"complete"] boolValue] && ![pending[@"gpu_start_ns"] unsignedLongLongValue]); ++checks;
  assert([pending[@"dependencies"] isEqual:@[@(producer)]]); ++checks;
  NSString *unordered = [NSString stringWithFormat:@"buffer_copy\n%llu\n%llu\n0\n%llu\n0\n64\n0\n\n", q2, a, b];
  request(unordered, nil, YES);
  request([NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n64\n0\n0\n\n", q2, a], nil, YES);
  uint64_t copied = copy(q2, a, 0, b, 0, 64, filled);
  uint64_t final = copy(q3, b, 0, a, 0, 64, copied);
  request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n64\n\n", b], nil, YES);
  NSString *label = @"copy \"quoted\"\nGPU 🌚";
  NSData *label_bytes = [label dataUsingEncoding:NSUTF8StringEncoding];
  request([NSString stringWithFormat:@"command_label\n%llu\n\n", final], label_bytes, NO);
  assert([profile(final)[@"label"] isEqual:label]); ++checks;
  request([NSString stringWithFormat:@"command_label\n%llu\n\n", final], [NSMutableData dataWithLength:257], YES);
  const uint8_t invalid[] = {0xff};
  request([NSString stringWithFormat:@"command_label\n%llu\n\n", final], [NSData dataWithBytes:invalid length:1], YES);
  assert([profile(final)[@"label"] isEqual:label]); ++checks;
  weak_a = context.handles[@(a)];
  weak_filled = context.handles[@(filled)];
  weak_queue = context.handles[@(q1)];
  close_handle(producer); close_handle(filled); close_handle(copied); close_handle(q1); close_handle(q2); close_handle(q3); close_handle(a);
  assert(weak_a && weak_filled && weak_queue); ++checks;
  gate.signaledValue = 1;
  wait_command(final, fail);
  NSDictionary *completed = profile(final);
  assert([completed[@"complete"] boolValue] && [completed[@"failed"] boolValue] == fail); ++checks;
  assert([completed[@"label"] isEqual:label] && [completed[@"operation"] isEqual:@"copy"]); ++checks;
  if (fail) {
    assert([completed[@"error"] containsString:@"dependency failed"]); ++checks;
    request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n64\n\n", b], nil, YES);
    uint64_t q = number(@"queue_new\n\n", nil);
    request([NSString stringWithFormat:@"buffer_fill\n%llu\n%llu\n0\n64\n0\n0\n\n", q, b], nil, YES);
    uint8_t repair[64] = {0};
    request([NSString stringWithFormat:@"buffer_write_raw\n%llu\n0\n64\n\n", b], [NSData dataWithBytes:repair length:64], NO);
    uint64_t repaired = fill(q, b, 0, 64, 73, 0); wait_command(repaired, NO);
    close_handle(repaired); close_handle(q);
  }
  uint8_t expected[64]; memset(expected, fail ? 73 : 42, 64);
  assert([download(b, 64) isEqualToData:[NSData dataWithBytes:expected length:64]]); ++checks;
  assert([profile(final) isEqual:completed]); ++checks;
  close_handle(final); request([NSString stringWithFormat:@"command_profile\n%llu\n\n", final], nil, YES);
  close_handle(b);
  }
  for (unsigned retry = 0; retry < 200 && (weak_a || weak_filled || weak_queue); ++retry) usleep(1000);
  assert(!weak_a && !weak_filled && !weak_queue); ++checks;
}

int main(void) {
  @autoreleasepool {
    assert(thea_compute_context().device);
    assert(!thea_compute_timestamp(NAN) && !thea_compute_timestamp(INFINITY) && !thea_compute_timestamp(-1) && !thea_compute_timestamp(0)); ++checks;
    assert(!thea_compute_timestamp((double)INT64_MAX / 1e9) && thea_compute_timestamp(1) == 1000000000); ++checks;
    data_controls(); format_and_commit_controls(); rejection_controls(); pending_and_failure(NO); pending_and_failure(YES);
    NSData *stats = request(@"stats\n\n", nil, NO);
    printf("PASS %u blit/profile controls; %.*s", checks, (int)stats.length, (const char *)stats.bytes);
  }
  return 0;
}
