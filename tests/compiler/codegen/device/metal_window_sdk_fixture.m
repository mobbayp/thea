// Native-only access makes pending work and window state deterministic. The
// public Thea interface exposes copied bytes and opaque handles, not pointers.
#include "../../../../library/metal/compute.m"

static unsigned controls;
#define CHECK(value) do { if (!(value)) {fprintf(stderr,"window SDK check failed at %d: %s\n",__LINE__,#value);abort();} ++controls; } while (0)
static NSData *request(NSString *header, NSData *tail, BOOL success) {
  NSMutableData *bytes = [[header dataUsingEncoding:NSASCIIStringEncoding] mutableCopy];
  if (tail) [bytes appendData:tail];
  void *reply = NULL; size_t length = 0;
  int status = thea_metal_compute(bytes.bytes, bytes.length, &reply, &length);
  NSData *result = [NSData dataWithBytes:reply length:length]; free(reply);
  CHECK((status == 0) == success); return result;
}
static uint64_t number(NSString *header, NSData *tail) {
  NSData *bytes = request(header,tail,YES);
  NSString *text = [[NSString alloc] initWithData:bytes encoding:NSASCIIStringEncoding];
  uint64_t value = 0;
  CHECK(thea_compute_unsigned([text stringByTrimmingCharactersInSet:NSCharacterSet.newlineCharacterSet],INT64_MAX,&value));return value;
}
static void release_handle(uint64_t value) {request([NSString stringWithFormat:@"release\n%llu\n\n",value],nil,YES);}
static void wait_command(uint64_t value) {
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",value],nil,YES);
  NSData *bytes=request([NSString stringWithFormat:@"command_profile\n%llu\n\n",value],nil,YES);
  NSDictionary *profile=[NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
  CHECK(profile && [profile[@"complete"] boolValue] && ![profile[@"failed"] boolValue]);
  CHECK([profile[@"operation"] isEqual:@"render"] || [profile[@"operation"] isEqual:@"present"]);
  CHECK([profile[@"gpu_start_ns"] unsignedLongLongValue] && [profile[@"gpu_end_ns"] unsignedLongLongValue]>=[profile[@"gpu_start_ns"] unsignedLongLongValue]);
}
static uint64_t acquire(uint64_t window) {
  NSData *reply;
  for (NSUInteger retry=0;retry<100;retry++) {
    reply=request([NSString stringWithFormat:@"window_frame\n%llu\n\n",window],nil,YES);
    if (reply.length) break;
    request([NSString stringWithFormat:@"window_poll\n%llu\n\n",window],nil,YES);
    [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
  }
  NSString *text=[[NSString alloc] initWithData:reply encoding:NSASCIIStringEncoding];
  NSArray *fields=[text componentsSeparatedByString:@"\n"];CHECK(fields.count==5);
  return [fields[0] longLongValue];
}
static NSString *draw(uint64_t pipeline,uint64_t queue,uint64_t target,uint64_t input,uint64_t sampler,uint64_t dependency,NSString *load) {
  NSMutableString *header=[NSMutableString stringWithFormat:@"render_submit\n%llu\n%llu\n%llu\n0\n%@\n0\n0\n0\n1\n1\ntriangles\n0\n3\n1\n0\n0\n0\n1\n%llu\n1\n%llu\n",pipeline,queue,target,load,input,sampler];
  [header appendString:dependency ? [NSString stringWithFormat:@"1\n%llu\n\n",dependency] : @"0\n\n"];return header;
}
static NSString *present(uint64_t frame,uint64_t queue,uint64_t dependency) {
  return [NSString stringWithFormat:@"window_present\n%llu\n%llu\n%@\n",frame,queue,dependency ? [NSString stringWithFormat:@"1\n%llu\n",dependency] : @"0\n"];
}
static NSString *paint(uint64_t pipeline,uint64_t queue,uint64_t output) {
  return [NSString stringWithFormat:@"submit_textures\n%llu\n%llu\n2\n3\n1\n8\n8\n1\n0\n0\n0\n0\n0\n1\n%llu\n0\n0\n\n",pipeline,queue,output];
}
static uint64_t make_window(void) {return number(@"window_new\n320\n192\n\n",[@"Thea GPU validation — 窗" dataUsingEncoding:NSUTF8StringEncoding]);}

int main(int argc,const char **argv) {
  @autoreleasepool {
    CHECK(argc==3);
    NSData *compute=[NSData dataWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]];
    NSData *render=[NSData dataWithContentsOfFile:[NSString stringWithUTF8String:argv[2]]];CHECK(compute.length>4 && render.length>4);
    TheaComputeContext *context=thea_compute_context();
    uint64_t q1=number(@"queue_new\n\n",nil),q2=number(@"queue_new\n\n",nil),q3=number(@"queue_new\n\n",nil);
    uint64_t cp=number(@"pipeline_new\nthea_entry\n\n",compute);
    uint64_t rp=number(@"render_pipeline_new\nbgra8unorm\nopaque\n0\n\n",render);
    uint64_t sampler=number(@"sampler_new\nnearest\nclamp\n\n",nil);
    uint64_t image=number(@"texture_new\nrgba8unorm\n13\n17\n\n",nil);
    uint64_t window=make_window();TheaMetalWindow *native=context.handles[@(window)].window;
    CHECK([native.native.title isEqualToString:@"Thea GPU validation — 窗"]);
    CHECK(native.layer.framebufferOnly && native.layer.allowsNextDrawableTimeout);
    CHECK([request([NSString stringWithFormat:@"window_poll\n%llu\n\n",window],nil,YES) isEqualToData:thea_compute_text(@"open\n")]);
    uint64_t frame=acquire(window),target=context.handles[@(frame)].target.token;
    CHECK(context.handles[@(target)].texture.width>0 && context.handles[@(target)].texture.height>0);
    request([NSString stringWithFormat:@"window_frame\n%llu\n\n",window],nil,NO);
    request([NSString stringWithFormat:@"texture_read\n%llu\n\n",target],nil,NO);
    request([NSString stringWithFormat:@"texture_write\n%llu\n\n",target],nil,NO);
    request([NSString stringWithFormat:@"release\n%llu\n\n",target],nil,NO);
    request(present(frame,q2,0),nil,NO);
    request(draw(rp,q2,target,image,sampler,0,@"load"),nil,NO);
    request(paint(cp,q1,target),nil,NO);
    dispatch_semaphore_t background=dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_DEFAULT,0),^{
      request([NSString stringWithFormat:@"window_poll\n%llu\n\n",window],nil,NO);
      request([NSString stringWithFormat:@"release\n%llu\n\n",window],nil,NO);
      request([NSString stringWithFormat:@"release\n%llu\n\n",frame],nil,NO);
      dispatch_semaphore_signal(background);
    });
    CHECK(dispatch_semaphore_wait(background,dispatch_time(DISPATCH_TIME_NOW,5*NSEC_PER_SEC))==0);
    release_handle(frame);CHECK(!context.handles[@(target)] && !native.outstanding);
    request(present(frame,q2,0),nil,NO);

    // Independent pixel control. This fixture alone disables framebufferOnly
    // before acquisition so a native blit can inspect the same rendered BGRA.
    native.layer.framebufferOnly=NO;
    frame=acquire(window);target=context.handles[@(frame)].target.token;
    uint64_t filled=number(paint(cp,q1,image),nil);
    uint64_t drawn=number(draw(rp,q2,target,image,sampler,filled,@"clear"),nil);wait_command(drawn);
    id<MTLTexture> surface=context.handles[@(target)].texture;
    NSUInteger row=(surface.width*4+255)&~(NSUInteger)255;
    id<MTLBuffer> pixels=[context.device newBufferWithLength:row*surface.height options:MTLResourceStorageModeShared];CHECK(pixels!=nil);
    id<MTLCommandBuffer> copy=[context.handles[@(q2)].queue commandBuffer];
    id<MTLBlitCommandEncoder> blit=[copy blitCommandEncoder];
    [blit copyFromTexture:surface sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0,0,0)
          sourceSize:MTLSizeMake(surface.width,surface.height,1) toBuffer:pixels destinationOffset:0
          destinationBytesPerRow:row destinationBytesPerImage:row*surface.height];
    [blit endEncoding];[copy commit];[copy waitUntilCompleted];CHECK(copy.status==MTLCommandBufferStatusCompleted);
    const uint8_t expected[4]={191,128,64,255};
    for (NSUInteger y=0;y<surface.height;y++) for (NSUInteger x=0;x<surface.width;x++)
      CHECK(memcmp((uint8_t *)pixels.contents+y*row+x*4,expected,4)==0);
    uint64_t shown=number(present(frame,q2,0),nil);wait_command(shown);
    CHECK(!context.handles[@(frame)] && !context.handles[@(target)]);
    request(present(frame,q2,0),nil,NO);release_handle(filled);release_handle(drawn);release_handle(shown);
    // The fixture's local references must not hold a drawable pool slot.
    surface=nil;copy=nil;blit=nil;pixels=nil;
    native.layer.framebufferOnly=YES;

    // A checked shader failure must propagate through an already queued
    // presentation, even though its borrowed target was consumed at submit.
    frame=acquire(window);target=context.handles[@(frame)].target.token;
    id<MTLSharedEvent> failed_gate=[context.device newSharedEvent];
    id<MTLCommandBuffer> failed_blocker=[context.handles[@(q2)].queue commandBuffer];
    [failed_blocker encodeWaitForEvent:failed_gate value:1];[failed_blocker commit];
    NSString *missing=[NSString stringWithFormat:@"render_submit\n%llu\n%llu\n%llu\n0\nclear\n0\n0\n0\n1\n1\ntriangles\n0\n3\n1\n0\n0\n0\n0\n0\n0\n\n",rp,q2,target];
    uint64_t bad=number(missing,nil);shown=number(present(frame,q3,bad),nil);
    failed_gate.signaledValue=1;
    request([NSString stringWithFormat:@"command_wait\n%llu\n\n",shown],nil,NO);
    release_handle(bad);release_handle(shown);

    // Cancelling a frame removes its handles while an encoded draw still owns
    // the native storage. It must not make later GPU execution use freed data.
    frame=acquire(window);target=context.handles[@(frame)].target.token;
    id<MTLSharedEvent> cancelled_gate=[context.device newSharedEvent];
    id<MTLCommandBuffer> cancelled_blocker=[context.handles[@(q2)].queue commandBuffer];
    [cancelled_blocker encodeWaitForEvent:cancelled_gate value:1];[cancelled_blocker commit];
    drawn=number(draw(rp,q2,target,image,sampler,0,@"clear"),nil);
    release_handle(frame);CHECK(!context.handles[@(target)] && !native.outstanding);
    cancelled_gate.signaledValue=1;wait_command(drawn);release_handle(drawn);

    // A queue gate makes the missing-dependency and pending-host checks
    // deterministic. Close every input, frame and window while work is pending.
    id<MTLSharedEvent> gate=[context.device newSharedEvent];CHECK(gate!=nil);
    id<MTLCommandBuffer> blocker=[context.handles[@(q1)].queue commandBuffer];
    [blocker encodeWaitForEvent:gate value:1];[blocker commit];
    frame=acquire(window);target=context.handles[@(frame)].target.token;
    filled=number(paint(cp,q1,image),nil);
    request([NSString stringWithFormat:@"texture_read\n%llu\n\n",image],nil,NO);
    request(draw(rp,q2,target,image,sampler,0,@"clear"),nil,NO);
    drawn=number(draw(rp,q2,target,image,sampler,filled,@"clear"),nil);
    request(present(frame,q3,0),nil,NO);
    shown=number(present(frame,q3,drawn),nil);
    request(draw(rp,q2,target,image,sampler,filled,@"clear"),nil,NO);
    for (NSNumber *handle in @[@(image),@(sampler),@(cp),@(rp),@(q1),@(q2),@(q3),@(filled),@(drawn),@(window)]) release_handle(handle.unsignedLongLongValue);
    CHECK(native.closed && native.native==nil && native.layer==nil);native=nil;
    NSString *stats=[[NSString alloc] initWithData:request(@"stats\n\n",nil,YES) encoding:NSASCIIStringEncoding];
    CHECK([stats containsString:@"windows=0\n"] && [stats containsString:@"frames=0\n"] && [stats containsString:@"pending=3\n"]);
    gate.signaledValue=1;wait_command(shown);release_handle(shown);

    window=make_window();native=context.handles[@(window)].window;
    [native.native setContentSize:NSMakeSize(384,256)];
    request([NSString stringWithFormat:@"window_poll\n%llu\n\n",window],nil,YES);
    CGSize size=thea_window_size(native);CHECK(size.width>=384 && size.height>=256);
    frame=acquire(window);CHECK(context.handles[@(frame)].target.texture.width==(NSUInteger)size.width);
    release_handle(frame);
    [native.native miniaturize:nil];
    for (NSUInteger retry=0;retry<100 && !native.native.miniaturized;retry++)
      [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
    CHECK(native.native.miniaturized);
    CHECK(request([NSString stringWithFormat:@"window_frame\n%llu\n\n",window],nil,YES).length==0);
    [native.native deminiaturize:nil];
    frame=acquire(window);target=context.handles[@(frame)].target.token;
    [native.native performClose:nil];CHECK(native.closed);
    CHECK([request([NSString stringWithFormat:@"window_poll\n%llu\n\n",window],nil,YES) isEqualToData:thea_compute_text(@"closed\n")]);
    CHECK(request([NSString stringWithFormat:@"window_frame\n%llu\n\n",window],nil,YES).length==0);
    CHECK([request([NSString stringWithFormat:@"window_size\n%llu\n\n",window],nil,YES) isEqualToData:thea_compute_text(@"0\n0\n")]);
    release_handle(window);CHECK(!context.handles[@(frame)] && !context.handles[@(target)]);native=nil;
    for (NSString *header in @[@"window_new\n0\n10\n\n",@"window_new\n8193\n10\n\n",@"window_new\n-1\n10\n\n",@"window_new\n10\n10\nextra\n\n",@"window_unknown\n\n",@"window_frame\n0\n\n",@"window_present\n0\n0\n0\n\n"]) request(header,nil,NO);
    uint8_t invalid[]={0xff},nul[]={65,0,66};
    request(@"window_new\n10\n10\n\n",[NSData dataWithBytes:invalid length:1],NO);
    request(@"window_new\n10\n10\n\n",[NSData dataWithBytes:nul length:3],NO);
    request(@"window_new\n10\n10\n\n",[NSMutableData dataWithLength:4097],NO);
    stats=[[NSString alloc] initWithData:request(@"stats\n\n",nil,YES) encoding:NSASCIIStringEncoding];
    for (NSString *key in @[@"handles",@"pending",@"windows",@"frames",@"textures",@"live_texture_bytes",@"live_buffer_bytes"])
      CHECK([stats containsString:[key stringByAppendingString:@"=0\n"]]);
    printf("%u window SDK checks passed\n",controls);
  }
  return 0;
}
