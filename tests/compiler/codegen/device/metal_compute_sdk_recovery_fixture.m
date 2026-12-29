// The normal SDK gate exercises actual device arithmetic failures. This
// fixture additionally forces the driver's terminal Error state while a real
// GPU consumer is waiting, without deliberately faulting the user's GPU.
#import <Foundation/Foundation.h>
#include <assert.h>
#include <pthread.h>
#ifndef THEA_COMPUTE_SOURCE
#error THEA_COMPUTE_SOURCE must name the tested SDK source
#endif
#include THEA_COMPUTE_SOURCE

@interface TheaSyntheticDriverCommand : NSObject
@property MTLCommandBufferStatus driver_status, wait_status;
@property NSUInteger waits, status_reads;
@end
@implementation TheaSyntheticDriverCommand
- (MTLCommandBufferStatus)status { self.status_reads++;return self.driver_status; }
- (void)waitUntilCompleted { self.waits++;self.driver_status=self.wait_status; }
- (NSError *)error {
  return [NSError errorWithDomain:MTLCommandBufferErrorDomain code:MTLCommandBufferErrorInternal
                        userInfo:@{NSLocalizedDescriptionKey:@"synthetic driver failure"}];
}
- (double)GPUStartTime { return 1; }
- (double)GPUEndTime { return 2; }
- (double)kernelStartTime { return 0.5; }
- (double)kernelEndTime { return 0.75; }
@end

@interface TheaRejectedRecoveryCommand : NSObject
@property uint64_t signal;
@end
@implementation TheaRejectedRecoveryCommand
- (void)encodeSignalEvent:(id<MTLEvent>)event value:(uint64_t)value { assert(event);self.signal=value; }
- (void)commit { [NSException raise:@"TheaSyntheticCommitFailure" format:@"synthetic recovery commit rejection"]; }
@end
@interface TheaRejectedRecoveryQueue : NSObject
@property BOOL reject_allocation;
@property NSUInteger command_attempts;
@property(strong) TheaRejectedRecoveryCommand *last_command;
@end
@implementation TheaRejectedRecoveryQueue
- (id)commandBuffer {
  self.command_attempts++;
  if (self.reject_allocation) return nil;
  self.last_command=[TheaRejectedRecoveryCommand new];return self.last_command;
}
@end
@interface TheaRejectedRecoveryDevice : NSObject
@property NSUInteger queue_attempts;
@end
@implementation TheaRejectedRecoveryDevice
- (id)newCommandQueueWithMaxCommandBufferCount:(NSUInteger)count { assert(count==4096);self.queue_attempts++;return nil; }
@end

static unsigned controls;
static NSData *request(NSString *header,NSData *tail,BOOL failure) {
  NSMutableData *bytes=[[header dataUsingEncoding:NSASCIIStringEncoding] mutableCopy];
  if(tail) [bytes appendData:tail];
  void *response=NULL;size_t size=0;
  int status=thea_metal_compute(bytes.bytes,bytes.length,&response,&size);
  assert(response);
  NSData *reply=[NSData dataWithBytes:response length:size];free(response);
  if((status!=0)!=failure) {
    fprintf(stderr,"unexpected recovery status for %s: %.*s\n",header.UTF8String,(int)size,(const char *)reply.bytes);
    abort();
  }
  ++controls;return reply;
}
static uint64_t number(NSString *header,NSData *tail) {
  NSData *data=request(header,tail,NO);
  NSString *text=[[NSString alloc] initWithData:data encoding:NSASCIIStringEncoding];
  return strtoull(text.UTF8String,NULL,10);
}
static void close_handle(uint64_t token) { request([NSString stringWithFormat:@"release\n%llu\n\n",token],nil,NO); }
static uint64_t submit(uint64_t pipeline,uint64_t queue,uint64_t source,uint64_t output,uint64_t dependency) {
  return number([NSString stringWithFormat:
    @"submit\n%llu\n%llu\n4\n1\n1\n32\n1\n1\n128\n2\n%llu\n%llu\n1\n3\n1\n2\n%u\n%@\n",
    pipeline,queue,source,output,dependency?1:0,
    dependency?[NSString stringWithFormat:@"%llu\n",dependency]:@""],nil);
}
static void wait_command(uint64_t command,BOOL failure) {
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",command],nil,failure);
}
static void normal_and_software_error(NSData *library) {
  TheaComputeContext *context=thea_compute_context();assert(!context.recovery_queue);
  uint64_t queue=number(@"queue_new\n\n",nil);
  uint64_t source=number(@"buffer_new\nf32\n128\n\n",nil);
  uint64_t output=number(@"buffer_new\nf32\n128\n\n",nil);
  uint64_t pipeline=number(@"pipeline_new\ntransform\n\n",library);
  uint64_t command=submit(pipeline,queue,source,output,0);wait_command(command,NO);
  assert(!context.recovery_queue);++controls;
  close_handle(command);close_handle(pipeline);
  pipeline=number(@"pipeline_new\nfail\n\n",library);
  command=submit(pipeline,queue,source,output,0);wait_command(command,YES);
  assert(!context.recovery_queue);++controls;
  close_handle(command);close_handle(pipeline);close_handle(source);close_handle(output);close_handle(queue);
}
static TheaComputeResource *synthetic_producer(TheaComputeContext *context,
                                               TheaComputeResource *queue,
                                               TheaComputeResource *buffer) {
  TheaComputeResource *producer=[TheaComputeResource new];
  producer.kind=THEA_COMMAND;producer.queue_token=queue.token;
  TheaSyntheticDriverCommand *driver=[TheaSyntheticDriverCommand new];
  driver.driver_status=MTLCommandBufferStatusCommitted;
  producer.command=(id<MTLCommandBuffer>)(id)driver;
  producer.event=[context.device newEvent];
  producer.failure_flag=[context.device newBufferWithLength:4 options:MTLResourceStorageModeShared];
  assert(producer.event&&producer.failure_flag);*(uint32_t *)producer.failure_flag.contents=0;
  producer.resources=buffer?@[queue,buffer]:@[queue];producer.dependencies=@[];producer.ancestors=[NSSet set];
  NSString *error=nil;assert(thea_compute_register(context,producer,&error)&&!error);
  context.inflight[@(producer.token)]=producer;
  if(buffer) [buffer.users addObject:@(producer.token)];
  context.submissions++;
  return producer;
}
static void recovery_consumer(NSData *library,BOOL already_signaled) {
  TheaComputeContext *context=thea_compute_context();
  uint64_t first_queue=number(@"queue_new\n\n",nil),second_queue=number(@"queue_new\n\n",nil);
  uint64_t source=number(@"buffer_new\nf32\n128\n\n",nil),output=number(@"buffer_new\nf32\n128\n\n",nil);
  uint64_t pipeline=number(@"pipeline_new\ntransform\n\n",library);
  [context.lock lock];
  TheaComputeResource *producer=synthetic_producer(context,context.handles[@(first_queue)],context.handles[@(source)]);
  uint64_t token=producer.token;
  __weak TheaComputeResource *weak_producer=producer;
  __weak TheaComputeResource *weak_buffer=context.handles[@(source)];
  TheaSyntheticDriverCommand *driver=(TheaSyntheticDriverCommand *)(id)producer.command;
  if(already_signaled) {
    id<MTLCommandQueue> setup=[context.device newCommandQueue];
    id<MTLCommandBuffer> signal=[setup commandBuffer];
    [signal encodeSignalEvent:producer.event value:1];[signal commit];[signal waitUntilCompleted];
    assert(signal.status==MTLCommandBufferStatusCompleted);++controls;
  }
  uint64_t consumer=submit(pipeline,second_queue,source,output,token);
  TheaComputeResource *consumer_resource=context.handles[@(consumer)];
  assert([consumer_resource.dependencies containsObject:producer]);++controls;
  // The producer's public identity and source storage disappear before its
  // driver failure. Only inflight ownership and the consumer dependency retain
  // them. For pre-signaled1, remove identities under this same lock so a host
  // refresh cannot observe a deliberately fabricated unfinished driver state.
  if(already_signaled) {
    [context.handles removeObjectForKey:@(token)];
    [context.handles removeObjectForKey:@(source)];
    [context.handles removeObjectForKey:@(first_queue)];
  } else {
    double replacement[128]={0};
    NSData *header=[[NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n128\n\n",source]
        dataUsingEncoding:NSASCIIStringEncoding];
    void *reply=NULL;size_t reply_size=0;
    assert(thea_metal_compute_f64(header.bytes,header.length,(const uint8_t *)replacement,128,&reply,&reply_size)==1&&reply);
    NSString *busy=[[NSString alloc] initWithBytes:reply length:reply_size encoding:NSUTF8StringEncoding];free(reply);
    assert([busy containsString:@"pending GPU"]);++controls;
    close_handle(token);close_handle(source);close_handle(first_queue);
    NSData *state=request([NSString stringWithFormat:@"command_poll\n%llu\n\n",consumer],nil,NO);
    assert([[[NSString alloc] initWithData:state encoding:NSASCIIStringEncoding] isEqualToString:@"pending\n"]);++controls;
  }
  producer=nil;
  assert(weak_producer&&weak_buffer&&context.inflight[@(token)]);++controls;
  // After proving SDK retention with every producer handle closed, take a
  // strong inspection reference; completion may release all SDK ownership.
  producer=weak_producer;
  driver.driver_status=MTLCommandBufferStatusError;
  [context.lock unlock];
  wait_command(consumer,YES);
  assert(context.recovery_queue&&producer.finished&&producer.failure);++controls;
  NSString *failure=consumer_resource.failure;
  assert([failure containsString:@"dependency failed"]&&[failure containsString:@"synthetic driver failure"]);++controls;
  assert(context.handles[@(output)].failure&&context.handles[@(output)].users.count==0);++controls;
  request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n128\n\n",output],nil,YES);
  request([NSString stringWithFormat:@"command_poll\n%llu\n\n",consumer],nil,YES);
  request([NSString stringWithFormat:@"command_elapsed\n%llu\n\n",consumer],nil,YES);
  // Finishing twice must not enqueue recovery again or publish a new result.
  id<MTLCommandQueue> recovery_queue=context.recovery_queue;
  uint64_t completed=context.completed;
  [context.lock lock];
  thea_compute_finish(context,producer);thea_compute_finish(context,consumer_resource);
  [context.lock unlock];
  assert(context.recovery_queue==recovery_queue&&context.completed==completed&&context.inflight.count==0);++controls;
  close_handle(consumer);close_handle(output);close_handle(pipeline);close_handle(second_queue);
}
static void rejected_recovery(unsigned mode) {
  TheaComputeContext *context=[TheaComputeContext new];
  TheaComputeResource *queue=[TheaComputeResource new];queue.kind=THEA_QUEUE;queue.token=1;
  TheaComputeResource *producer=synthetic_producer(context,queue,nil);
  ((TheaSyntheticDriverCommand *)(id)producer.command).driver_status=MTLCommandBufferStatusError;
  TheaRejectedRecoveryQueue *rejected=nil;
  TheaRejectedRecoveryDevice *rejected_device=nil;
  if(mode==0) {
    rejected_device=[TheaRejectedRecoveryDevice new];
    context.device=(id<MTLDevice>)(id)rejected_device;
  }
  else {
    rejected=[TheaRejectedRecoveryQueue new];rejected.reject_allocation=mode==1;
    context.recovery_queue=(id<MTLCommandQueue>)(id)rejected;
  }
  [context.lock lock];thea_compute_finish(context,producer);[context.lock unlock];
  assert(producer.finished&&producer.failure&&[producer.failure containsString:@"recovery"]&&[producer.failure containsString:@"time out"]);
  assert(context.inflight.count==0&&context.completed==1);++controls;
  if(mode==2) { assert(rejected.last_command.signal==2);++controls; }
  assert(mode==0?rejected_device.queue_attempts==1:rejected.command_attempts==1);++controls;
  [context.lock lock];thea_compute_finish(context,producer);[context.lock unlock];
  assert(context.completed==1);++controls;
  assert(mode==0?rejected_device.queue_attempts==1:rejected.command_attempts==1);++controls;
  [context.handles removeObjectForKey:@(producer.token)];
  assert(context.handles.count==0&&context.inflight.count==0);++controls;
}
// The consumer has a terminal GPU status while host observation of its
// producer deliberately lags. No hardware fault or timing race is required.
static TheaComputeResource *delayed_command(TheaComputeContext *context,uint64_t token,
                                           MTLCommandBufferStatus status) {
  TheaComputeResource *value=[TheaComputeResource new];value.kind=THEA_COMMAND;value.token=token;
  TheaSyntheticDriverCommand *driver=[TheaSyntheticDriverCommand new];driver.driver_status=status;
  driver.wait_status=MTLCommandBufferStatusCompleted;value.command=(id<MTLCommandBuffer>)(id)driver;
  context.inflight[@(token)]=value;return value;
}
static void delayed_dependency(unsigned mode) {
  TheaComputeContext *context=[TheaComputeContext new];
  __weak TheaComputeResource *weak_producer;
  __weak TheaComputeResource *weak_consumer;
  __weak TheaComputeResource *weak_last;
  @autoreleasepool {
    TheaComputeResource *producer=delayed_command(context,1,MTLCommandBufferStatusCommitted);
    TheaComputeResource *consumer=delayed_command(context,2,MTLCommandBufferStatusCompleted);
    TheaComputeResource *last=delayed_command(context,3,MTLCommandBufferStatusCompleted);
    TheaComputeResource *output=[TheaComputeResource new];output.kind=THEA_BUFFER;
    output.users=[NSMutableSet setWithArray:@[@2,@3]];
    consumer.dependencies=@[producer];last.dependencies=@[consumer];
    consumer.resources=@[output];last.resources=@[output];
    producer.event=[context.device newEvent];
    producer.failure_flag=[context.device newBufferWithLength:4 options:MTLResourceStorageModeShared];
    assert(producer.failure_flag&&producer.event);*(uint32_t *)producer.failure_flag.contents=0;
    weak_producer=producer;weak_consumer=consumer;weak_last=last;
    [context.lock lock];thea_compute_finish(context,last);
    assert(!producer.finished&&!consumer.finished&&!last.finished&&context.completed==0);++controls;
    assert(context.inflight.count==3&&output.users.count==2);++controls;
    assert(producer.waiters.count==1&&consumer.waiters.count==1);++controls;
    // Repeated polling must neither duplicate reverse edges nor clear users.
    thea_compute_finish(context,last);
    assert(producer.waiters.count==1&&consumer.waiters.count==1&&output.users.count==2);++controls;
    if(mode==1) *(uint32_t *)producer.failure_flag.contents=7;
    ((TheaSyntheticDriverCommand *)(id)producer.command).driver_status=
      mode==2?MTLCommandBufferStatusError:MTLCommandBufferStatusCompleted;
    thea_compute_finish(context,producer);[context.lock unlock];
    assert(producer.finished&&consumer.finished&&last.finished&&context.completed==3);++controls;
    assert(!context.inflight.count&&!output.users.count);++controls;
    assert((producer.failure!=nil)==(mode!=0)&&(consumer.failure!=nil)==(mode!=0)&&
           (last.failure!=nil)==(mode!=0)&&(output.failure!=nil)==(mode!=0));++controls;
    if(mode) {
      assert([last.failure containsString:@"dependency failed"]&&last.failure.length<200);++controls;
    }
    assert(!producer.waiters&&!consumer.waiters&&!last.waiters);++controls;
    producer=nil;consumer=nil;last=nil;
  }
  assert(!weak_producer&&!weak_consumer&&!weak_last);++controls;
}
static void delayed_wait(void) {
  TheaComputeContext *context=[TheaComputeContext new];
  TheaComputeResource *producer=delayed_command(context,1,MTLCommandBufferStatusCommitted);
  TheaComputeResource *consumer=delayed_command(context,2,MTLCommandBufferStatusCompleted);
  consumer.dependencies=@[producer];
  producer.failure_flag=[context.device newBufferWithLength:4 options:MTLResourceStorageModeShared];
  assert(producer.failure_flag);*(uint32_t *)producer.failure_flag.contents=9;
  TheaSyntheticDriverCommand *first=(id)producer.command,*second=(id)consumer.command;
  [context.lock lock];thea_compute_wait(context,consumer);thea_compute_finish(context,consumer);[context.lock unlock];
  assert(first.waits==1&&second.waits==1);++controls;
  assert(consumer.finished&&producer.finished&&[consumer.failure containsString:@"device error 9"]);++controls;
  assert(!context.inflight.count&&context.completed==2);++controls;
}
typedef struct { __unsafe_unretained TheaComputeContext *context;
                 __unsafe_unretained TheaComputeResource *last; } FinishThread;
static void *finish_small_stack(void *opaque) { @autoreleasepool {
  FinishThread *input=opaque;[input->context.lock lock];
  thea_compute_finish(input->context,input->last);[input->context.lock unlock];
} return NULL; }
static void deep_dependencies(void) {
  TheaComputeContext *context=[TheaComputeContext new];
  NSMutableArray<TheaComputeResource *> *chain=[NSMutableArray new];
  for(uint64_t i=1;i<=4096;++i) {
    TheaComputeResource *value=delayed_command(context,i,MTLCommandBufferStatusCompleted);
    if(chain.count) value.dependencies=@[chain.lastObject];
    else {
      value.failure_flag=[context.device newBufferWithLength:4 options:MTLResourceStorageModeShared];
      assert(value.failure_flag);*(uint32_t *)value.failure_flag.contents=11;
    }
    [chain addObject:value];
  }
  FinishThread input={context,chain.lastObject};pthread_attr_t attr;pthread_t thread;
  assert(!pthread_attr_init(&attr)&&!pthread_attr_setstacksize(&attr,128*1024));
  assert(!pthread_create(&thread,&attr,finish_small_stack,&input));pthread_attr_destroy(&attr);
  assert(!pthread_join(thread,NULL));++controls;
  assert(context.completed==4096&&!context.inflight.count);++controls;
  for(TheaComputeResource *value in chain) {
    assert(value.finished&&[value.failure containsString:@"device error 11"]&&value.failure.length<200);
    assert(!value.command&&!value.dependencies&&!value.waiters);++controls;
  }
}
static NSData *local_request(TheaComputeContext *context,NSArray<NSString *> *lines,BOOL failure) {
  NSString *error=nil;TheaComputeRequest request={lines,0,NULL,0};
  [context.lock lock];NSData *reply=thea_compute_perform(context,&request,&error);[context.lock unlock];
  assert((error!=nil)==failure&&(reply!=nil)!=failure);++controls;return reply;
}
static void targeted_observation(void) {
  TheaComputeContext *context=[TheaComputeContext new];context.next_token=10000;
  uint64_t token=strtoull([[NSString alloc] initWithData:local_request(context,@[@"buffer_new",@"u8",@"1"],NO)
                                            encoding:NSASCIIStringEncoding].UTF8String,NULL,10);
  NSString *buffer_token=[NSString stringWithFormat:@"%llu",token];
  TheaComputeResource *buffer=context.handles[@(token)];
  NSMutableArray<TheaSyntheticDriverCommand *> *drivers=[NSMutableArray new];
  for(uint64_t i=1;i<=4096;++i) {
    TheaComputeResource *value=delayed_command(context,i,MTLCommandBufferStatusCommitted);
    [drivers addObject:(id)value.command];
  }
  for(unsigned i=0;i<32;++i) local_request(context,@[@"device_info"],NO);
  local_request(context,@[@"buffer_download",buffer_token,@"0",@"1"],NO);
  local_request(context,@[@"queue_new"],NO);
  for(TheaSyntheticDriverCommand *driver in drivers) assert(driver.status_reads==0);++controls;
  // A nonblocking profile targets one command, even at the inflight limit.
  context.handles[@4096]=context.inflight[@4096];
  NSData *profile_bytes=local_request(context,@[@"command_profile",@"4096"],NO);
  NSDictionary *profile=[NSJSONSerialization JSONObjectWithData:profile_bytes options:0 error:NULL];
  assert(profile&&![profile[@"complete"] boolValue]&&![profile[@"gpu_start_ns"] unsignedLongLongValue]);++controls;
  for(NSUInteger i=0;i<drivers.count;++i) assert(drivers[i].status_reads==(i==4095?1:0));++controls;
  drivers[4095].status_reads=0;[context.handles removeObjectForKey:@4096];
  // Statistics deliberately observes every command, even with no open data handles.
  local_request(context,@[@"stats"],NO);
  for(TheaSyntheticDriverCommand *driver in drivers) { assert(driver.status_reads==1);driver.status_reads=0; }++controls;
  TheaComputeResource *first=context.inflight[@1],*second=context.inflight[@2];
  first.resources=@[buffer];second.resources=@[buffer];buffer.users=[NSMutableSet setWithArray:@[@1,@2]];
  first.failure_flag=[context.device newBufferWithLength:4 options:MTLResourceStorageModeShared];
  assert(first.failure_flag);*(uint32_t *)first.failure_flag.contents=13;
  drivers[0].driver_status=MTLCommandBufferStatusCompleted;
  local_request(context,@[@"buffer_download",buffer_token,@"0",@"1"],YES);
  assert(first.finished&&buffer.failure&&buffer.users.count==1&&[buffer.users containsObject:@2]);++controls;
  assert(drivers[0].status_reads==2&&drivers[1].status_reads==1);++controls;
  for(NSUInteger i=2;i<drivers.count;++i) assert(!drivers[i].status_reads);++controls;
  // Closing the data identity remains immediate while its pending owner retains it.
  local_request(context,@[@"release",buffer_token],NO);
  assert(!context.handles[@(token)]&&second.resources[0]==buffer);++controls;
  drivers[1].driver_status=MTLCommandBufferStatusCompleted;
  [context.lock lock];thea_compute_finish(context,second);[context.lock unlock];
  assert(!buffer.users.count&&!second.resources);++controls;
  // The capacity guard must sweep terminal commands whose callbacks lag.
  for(TheaSyntheticDriverCommand *driver in drivers) driver.driver_status=MTLCommandBufferStatusCompleted;
  delayed_command(context,4097,MTLCommandBufferStatusCompleted);delayed_command(context,4098,MTLCommandBufferStatusCompleted);
  assert(context.inflight.count==4096);++controls;
  [context.lock lock];assert(thea_compute_capacity(context));[context.lock unlock];
  assert(!context.inflight.count&&context.completed==4098);++controls;
}
int main(int argc,char **argv) { @autoreleasepool {
  assert(argc==2);
  NSData *library=[NSData dataWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]];assert(library);
  normal_and_software_error(library);
  recovery_consumer(library,NO);recovery_consumer(library,YES);
  for(unsigned mode=0;mode<3;++mode) { rejected_recovery(mode);delayed_dependency(mode); }
  delayed_wait();deep_dependencies();targeted_observation();
  NSData *stats=request(@"stats\n\n",nil,NO);
  NSString *state=[[NSString alloc] initWithData:stats encoding:NSASCIIStringEncoding];
  assert([state containsString:@"handles=0\n"]&&[state containsString:@"pending=0\n"]&&[state containsString:@"live_buffer_bytes=0\n"]);
  fprintf(stdout,"PASS %u recovery controls; %s",controls,state.UTF8String);
} }
