// Real GPU lifetime and protocol checks with deterministic pending commands.
// Including the boundary lets this fixture put a queue behind a shared event;
// the public package exposes no raw native resource or mutable pointer.
#include "../../../../library/metal/compute.m"
#include <assert.h>

// Exercise the unsupported-capability path even on newer hardware.
@interface TheaNoFloatFilterDevice : NSProxy
@property(strong) id<MTLDevice> real;
@end
@implementation TheaNoFloatFilterDevice
- (BOOL)supports32BitFloatFiltering {return NO;}
- (NSMethodSignature *)methodSignatureForSelector:(SEL)selector {return [(NSObject *)self.real methodSignatureForSelector:selector];}
- (void)forwardInvocation:(NSInvocation *)invocation {[invocation invokeWithTarget:self.real];}
@end

static unsigned controls;
#define CHECK(value) do { if (!(value)) {fprintf(stderr,"graphics SDK check failed at %d: %s\n",__LINE__,#value);abort();} ++controls; } while (0)

static NSData *request(NSString *header, NSData *payload, BOOL success) {
  NSMutableData *bytes = [[header dataUsingEncoding:NSASCIIStringEncoding] mutableCopy];
  if (payload) [bytes appendData:payload];
  void *reply = NULL; size_t length = 0;
  int status = thea_metal_compute(bytes.bytes, bytes.length, &reply, &length);
  NSData *result = [NSData dataWithBytes:reply length:length];
  free(reply);
  CHECK((status == 0) == success);
  return result;
}
static uint64_t number(NSString *header, NSData *payload) {
  NSData *bytes = request(header, payload, YES);
  NSString *text = [[NSString alloc] initWithData:bytes encoding:NSASCIIStringEncoding];
  uint64_t value = 0;
  CHECK(thea_compute_unsigned([text stringByTrimmingCharactersInSet:NSCharacterSet.newlineCharacterSet], INT64_MAX, &value));
  return value;
}
static void release_handle(uint64_t handle) {
  request([NSString stringWithFormat:@"release\n%llu\n\n",handle],nil,YES);
}
static NSString *draw_header(uint64_t pipeline,uint64_t queue,uint64_t target,uint64_t depth,
                             NSString *load,uint64_t count,uint64_t texture,uint64_t sampler,uint64_t dependency) {
  NSMutableString *header = [NSMutableString stringWithFormat:
    @"render_submit\n%llu\n%llu\n%llu\n%llu\n%@\n0\n0\n0\n1\n1\ntriangles\n0\n%llu\n1\n0\n0\n0\n",pipeline,queue,target,depth,load,count];
  [header appendString:texture ? [NSString stringWithFormat:@"1\n%llu\n",texture] : @"0\n"];
  [header appendString:sampler ? [NSString stringWithFormat:@"1\n%llu\n",sampler] : @"0\n"];
  [header appendString:dependency ? [NSString stringWithFormat:@"1\n%llu\n",dependency] : @"0\n"];
  [header appendString:@"\n"];
  return header;
}
static void wait_command(uint64_t command, BOOL success) {
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",command],nil,success);
  NSData *bytes=request([NSString stringWithFormat:@"command_profile\n%llu\n\n",command],nil,YES);
  NSDictionary *value=[NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
  CHECK(value && [value[@"complete"] boolValue] && [value[@"failed"] boolValue]==!success);
  CHECK([value[@"operation"] isEqual:@"render"] && [value[@"entry"] isEqual:@"thea_vertex_entry + thea_fragment_entry"]);
  CHECK([value[@"gpu_start_ns"] unsignedLongLongValue] && [value[@"gpu_end_ns"] unsignedLongLongValue]>=[value[@"gpu_start_ns"] unsignedLongLongValue]);
}

int main(int argc, const char **argv) {
  @autoreleasepool {
    CHECK(argc == 2);
    NSData *library = [NSData dataWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]];
    CHECK(library.length > 4);
    uint64_t q1 = number(@"queue_new\n\n",nil), q2 = number(@"queue_new\n\n",nil);
    uint64_t pipeline = number(@"render_pipeline_new\nrgba8unorm\nopaque\n0\n\n",library);
    uint64_t sampler = number(@"sampler_new\nnearest\nclamp\n\n",nil);
    uint8_t texels[16] = {32,96,160,255,32,96,160,255,32,96,160,255,32,96,160,255};
    uint64_t source = number(@"texture_new\nrgba8unorm\n2\n2\n\n",[NSData dataWithBytes:texels length:16]);
    uint64_t t1 = number(@"texture_new\nrgba8unorm\n13\n17\n\n",nil);
    uint64_t t2 = number(@"texture_new\nrgba8unorm\n13\n17\n\n",nil);
    TheaComputeContext *context = thea_compute_context();
    id<MTLCommandQueue> native_queue = context.handles[@(q1)].queue;
    id<MTLSharedEvent> gate = [context.device newSharedEvent];
    CHECK(gate != nil);
    id<MTLCommandBuffer> blocker = [native_queue commandBuffer];
    [blocker encodeWaitForEvent:gate value:1]; [blocker commit];
    uint64_t first = number(draw_header(pipeline,q1,t1,0,@"clear",3,source,sampler,0),nil);
    request([NSString stringWithFormat:@"texture_read\n%llu\n\n",source],nil,NO);
    request([NSString stringWithFormat:@"texture_write\n%llu\n\n",source],[NSData dataWithBytes:texels length:16],NO);
    request(draw_header(pipeline,q2,t2,0,@"clear",3,t1,sampler,0),nil,NO);
    uint64_t second = number(draw_header(pipeline,q2,t2,0,@"clear",3,t1,sampler,first),nil);
    // Every handle used by either pending draw may close. The commands own
    // the actual Metal resources and the first producer's completion edge.
    for (NSNumber *handle in @[@(source),@(t1),@(pipeline),@(sampler),@(q1),@(q2),@(first)])
      release_handle(handle.unsignedLongLongValue);
    NSData *pending_stats = request(@"stats\n\n",nil,YES);
    NSString *pending_text = [[NSString alloc] initWithData:pending_stats encoding:NSASCIIStringEncoding];
    CHECK([pending_text containsString:@"pending=2\n"]);
    CHECK([pending_text containsString:@"live_texture_bytes=1784\n"]);
    gate.signaledValue = 1;
    wait_command(second,YES);
    NSData *pixels = request([NSString stringWithFormat:@"texture_read\n%llu\n\n",t2],nil,YES);
    CHECK(pixels.length == 13*17*4);
    for (size_t i=0;i<pixels.length;i++) CHECK(((const uint8_t *)pixels.bytes)[i] == texels[i%4]);
    release_handle(second); release_handle(t2);

    uint64_t q = number(@"queue_new\n\n",nil);
    uint64_t p = number(@"render_pipeline_new\nrgba8unorm\nopaque\n1\n\n",library);
    uint64_t target = number(@"texture_new\nrgba8unorm\n13\n17\n\n",nil);
    uint64_t depth = number(@"texture_new\ndepth32float\n13\n17\n\n",nil);
    request(draw_header(p,q,target,depth,@"load",0,0,0,0),nil,NO);
    request(draw_header(p,q,target,0,@"clear",0,0,0,0),nil,NO);
    uint64_t clear = number(draw_header(p,q,target,depth,@"clear",0,0,0,0),nil);
    uint64_t load = number(draw_header(p,q,target,depth,@"load",0,0,0,0),nil);
    wait_command(load,YES);
    release_handle(clear);release_handle(load);
    request([NSString stringWithFormat:@"texture_read\n%llu\n\n",depth],nil,NO);
    uint64_t wrong = number(@"texture_new\ndepth32float\n3\n3\n\n",nil);
    request(draw_header(p,q,target,wrong,@"clear",0,0,0,0),nil,NO);
    release_handle(wrong);
    // A missing texture is a checked shader error, with normal command poison.
    uint64_t failed = number(draw_header(p,q,target,depth,@"clear",3,0,0,0),nil);
    wait_command(failed,NO);
    request([NSString stringWithFormat:@"texture_read\n%llu\n\n",target],nil,NO);
    request(draw_header(p,q,target,depth,@"load",0,0,0,0),nil,NO);
    request(draw_header(p,q,target,depth,@"clear",0,0,0,failed),nil,NO);
    uint64_t recover = number(draw_header(p,q,target,depth,@"clear",0,0,0,0),nil);
    wait_command(recover,YES);
    pixels = request([NSString stringWithFormat:@"texture_read\n%llu\n\n",target],nil,YES);
    for (size_t i=0;i<pixels.length;i++) CHECK(((const uint8_t *)pixels.bytes)[i] == (i%4==3 ? 255 : 0));
    for (NSNumber *handle in @[@(recover),@(failed),@(p),@(target),@(depth),@(q)]) release_handle(handle.unsignedLongLongValue);
    // Raw color transfers preserve every bit and reject short/long payloads
    // before modifying the resource, including f16/f32 NaN bit patterns.
    for (NSString *format in @[@"rgba8unorm",@"rgba16float",@"rgba32float"]) {
      uint64_t size = 3*5*thea_render_pixel_bytes(thea_render_format(format));
      NSMutableData *bytes = [NSMutableData dataWithLength:(NSUInteger)size];
      for (size_t i=0;i<size;i++) ((uint8_t *)bytes.mutableBytes)[i]=(uint8_t)(i*37);
      uint64_t texture = number([NSString stringWithFormat:@"texture_new\n%@\n3\n5\n\n",format],bytes);
      NSString *read = [NSString stringWithFormat:@"texture_read\n%llu\n\n",texture];
      NSString *write = [NSString stringWithFormat:@"texture_write\n%llu\n\n",texture];
      CHECK([request(read,nil,YES) isEqualToData:bytes]);
      request(write,[bytes subdataWithRange:NSMakeRange(0,(NSUInteger)size-1)],NO);
      CHECK([request(read,nil,YES) isEqualToData:bytes]);
      request(write,bytes,YES);CHECK([request(read,nil,YES) isEqualToData:bytes]);
      release_handle(texture);request(read,nil,NO);
    }
    uint64_t fq = number(@"queue_new\n\n",nil);
    uint64_t fp = number(@"render_pipeline_new\nrgba8unorm\nopaque\n0\n\n",library);
    uint64_t fs = number(@"sampler_new\nlinear\nclamp\n\n",nil);
    uint64_t ft = number(@"texture_new\nrgba32float\n2\n2\n\n",nil);
    uint64_t fo = number(@"texture_new\nrgba8unorm\n13\n17\n\n",nil);
    id<MTLDevice> real_device = context.device;
    TheaNoFloatFilterDevice *proxy = [TheaNoFloatFilterDevice alloc]; proxy.real = real_device;
    context.device = (id<MTLDevice>)proxy;
    @try {request(draw_header(fp,fq,fo,0,@"clear",3,ft,fs,0),nil,NO);}
    @finally {context.device = real_device;}
    for (NSNumber *handle in @[@(fq),@(fp),@(fs),@(ft),@(fo)]) release_handle(handle.unsignedLongLongValue);

    for (NSString *bad in @[@"texture_new\nrgba8unorm\n1\n1\nextra\n\n",@"texture_new\nrgba8unorm\n-1\n1\n\n",
       @"sampler_new\nlinear\nclamp\nextra\n\n",@"render_pipeline_new\nrgba8unorm\nopaque\n2\n\n",
       @"render_submit\n0\n0\n0\n\n"]) request(bad,nil,NO);
    NSData *stats = request(@"stats\n\n",nil,YES);
    NSString *text = [[NSString alloc] initWithData:stats encoding:NSASCIIStringEncoding];
    for (NSString *key in @[@"handles",@"buffers",@"queues",@"pipelines",@"commands",@"pending",@"live_buffer_bytes",
                            @"textures",@"samplers",@"render_pipelines",@"live_texture_bytes"])
      CHECK([text containsString:[key stringByAppendingString:@"=0\n"]]);
    printf("PASS graphics SDK %u controls; copied pixels, pending dependencies, retained resources, depth and poison recovery\n",controls);
  }
  return 0;
}
