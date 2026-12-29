#import <Foundation/Foundation.h>
#include <assert.h>
#include <float.h>
#include <math.h>
#include <stdint.h>
#include <unistd.h>
#include <stdatomic.h>
int thea_metal_compute(const uint8_t *, size_t, void **, size_t *);
int thea_metal_compute_f64(const uint8_t *, size_t, const uint8_t *, size_t, void **, size_t *);

static _Atomic unsigned checks;
static NSData *request(NSString *header, NSData *tail, BOOL failure) {
  NSMutableData *bytes = [[header dataUsingEncoding:NSASCIIStringEncoding] mutableCopy];
  if (tail) [bytes appendData:tail];
  void *reply = NULL; size_t size = 0;
  int result = thea_metal_compute(bytes.bytes, bytes.length, &reply, &size);
  assert(reply);
  NSData *data = [NSData dataWithBytes:reply length:size]; free(reply);
  if ((result != 0) != failure) {
    fprintf(stderr, "unexpected status for %s: %.*s\n", header.UTF8String, (int)size, (const char *)data.bytes);
    abort();
  }
  ++checks;
  return data;
}
static NSData *request_f64_bytes(const uint8_t *header,size_t header_size,
                                  const uint8_t *values,size_t count,BOOL failure) {
  void *reply=NULL;size_t size=0;
  int result=thea_metal_compute_f64(header,header_size,values,count,&reply,&size);
  assert(reply);
  NSData *data=[NSData dataWithBytes:reply length:size];free(reply);
  if((result!=0)!=failure) {
    fprintf(stderr,"unexpected split binary64 status: %.*s\n",(int)size,(const char *)data.bytes);
    abort();
  }
  ++checks;return data;
}
static NSData *request_f64(NSString *header,const void *values,size_t count,BOOL failure) {
  NSData *bytes=[header dataUsingEncoding:NSASCIIStringEncoding];
  return request_f64_bytes(bytes.bytes,bytes.length,values,count,failure);
}
static uint64_t number(NSString *header, NSData *tail) {
  NSData *data=request(header,tail,NO);
  NSString *text=[[NSString alloc] initWithData:data encoding:NSASCIIStringEncoding];
  return strtoull(text.UTF8String,NULL,10);
}
static void close_handle(uint64_t token) {
  request([NSString stringWithFormat:@"release\n%llu\n\n",token],nil,NO);
}
static uint64_t submit(uint64_t p,uint64_t q,uint64_t a,uint64_t b,uint64_t dep) {
  NSString *h=[NSString stringWithFormat:
    @"submit\n%llu\n%llu\n4\n1\n1\n32\n1\n1\n128\n2\n%llu\n%llu\n1\n3\n1\n2\n%u\n%@\n",
    p,q,a,b,dep?1:0,dep?[NSString stringWithFormat:@"%llu\n",dep]:@""];
  // The format already puts one newline after the optional dependency list;
  // this is the blank header terminator (dep==0 still has its count newline).
  return number(h,nil);
}
static void protocol_errors(void) {
  const NSString *invalid[] = {
    @"", @"stats\n", @"stats\r\n\n", @"unknown\n\n", @"stats\nextra\n\n",
    @"release\n-1\n\n", @"release\n9223372036854775808\n\n",
    @"release\n18446744073709551616\n\n", @"release\n+1\n\n",
    @"buffer_new\nfloat\n1\n\n", @"buffer_new\nu8\n-1\n\n",
    @"buffer_new\nu8\n1\nextra\n\n", @"pipeline_new\nnot-an-identifier\n\n",
    @"pipeline_new\nvalid\n\n", @"queue_new\n\nextra"
  };
  for (size_t i = 0; i < sizeof(invalid) / sizeof(*invalid); ++i)
    request((NSString *)invalid[i], nil, YES);
  request([@"stats" stringByPaddingToLength:514 withString:@"x" startingAtIndex:0],nil,YES);
  request([@"stats\n" stringByPaddingToLength:32770 withString:@"x\n" startingAtIndex:0],nil,YES);
  uint8_t embedded[] = {'s','t','a','t','s',0,'\n','\n'};
  void *reply = NULL; size_t length = 0;
  assert(thea_metal_compute(embedded,sizeof(embedded),&reply,&length)==1&&reply&&length);
  free(reply); ++checks;
  assert(thea_metal_compute(NULL,0,&reply,&length)==1&&reply&&length);
  free(reply); ++checks;
  assert(thea_metal_compute((const uint8_t *)"stats\n\n",7,NULL,&length)==1); ++checks;
  assert(thea_metal_compute((const uint8_t *)"stats\n\n",7,&reply,NULL)==1); ++checks;
  const uint8_t original[]="buffer_new\nf32\n1\n\n";
  for(size_t mutation=0;mutation<sizeof(original)-1;++mutation) {
    uint8_t guarded[sizeof(original)+64]; memset(guarded,0xa5,sizeof(guarded));
    memcpy(guarded+32,original,sizeof(original)-1); guarded[32+mutation]=0;
    assert(thea_metal_compute(guarded+32,sizeof(original)-1,&reply,&length)==1&&reply&&length);
    free(reply); ++checks;
    for(size_t i=0;i<32;++i) assert(guarded[i]==0xa5&&guarded[32+sizeof(original)-1+i]==0xa5);
  }
}
static void binary_upload_controls(void) {
  const float guard=42.5f;
  float initial[16]; for(unsigned i=0;i<16;++i) initial[i]=guard;
  double values[]={0.1,-0.0,INFINITY,-INFINITY,NAN,-NAN,0x1p-149,3.409866069387818e33};
  uint64_t target=number(@"buffer_new\nf32\n16\n\n",[NSData dataWithBytes:initial length:sizeof(initial)]);
  NSString *header=[NSString stringWithFormat:@"buffer_upload_f64\n%llu\n3\n8\n\n",target];
  request(header,[NSData dataWithBytes:values length:sizeof(values)],NO);
  NSData *observed=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n16\n\n",target],nil,NO);
  const float *actual=observed.bytes;
  for(unsigned i=0;i<16;++i) {
    if(i<3||i>=11) assert(actual[i]==guard);
    else {
      float expected=(float)values[i-3];
      if(isnan(expected)) assert(isnan(actual[i])&&signbit(actual[i])==signbit(expected));
      else assert(memcmp(&actual[i],&expected,sizeof(expected))==0);
    }
  }
  assert(((const uint32_t *)observed.bytes)[10]==0x77281e90);
  request(header,[NSData dataWithBytes:values length:sizeof(values)-1],YES);
  uint8_t extra[sizeof(values)+1]; memcpy(extra,values,sizeof(values)); extra[sizeof(values)]=0;
  request(header,[NSData dataWithBytes:extra length:sizeof(extra)],YES);
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n16\n1\n\n",target],
          [NSData dataWithBytes:values length:8],YES);
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n18446744073709551615\n\n",target],nil,YES);
  double overflow[]={3.0,DBL_MAX};
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n4\n2\n\n",target],
          [NSData dataWithBytes:overflow length:sizeof(overflow)],YES);
  NSData *unchanged=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n16\n\n",target],nil,NO);
  assert([unchanged isEqualToData:observed]);
  // Empty payloads are valid only for an exact zero element count.
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n16\n0\n\n",target],nil,NO);
  close_handle(target);
  request(header,[NSData dataWithBytes:values length:sizeof(values)],YES);
  uint64_t integer=number(@"buffer_new\nu64\n1\n\n",nil);
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n1\n\n",integer],
          [NSData dataWithBytes:values length:8],YES);
  close_handle(integer);
  uint64_t empty=number(@"buffer_new\nf16\n0\n\n",nil);
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n0\n\n",empty],nil,NO);
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n0\n\n",empty],
          [NSData dataWithBytes:values length:8],YES);
  close_handle(empty);
  double half_values[]={1.5,-2.0,-0.0,INFINITY,-INFINITY,NAN,-NAN,0x1p-24,
                        1.00048828125+0x1p-40,1.00146484375-0x1p-40};
  uint64_t half=number(@"buffer_new\nf16\n10\n\n",nil);
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n10\n\n",half],
          [NSData dataWithBytes:half_values length:sizeof(half_values)],NO);
  NSData *half_bytes=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n10\n\n",half],nil,NO);
  const uint16_t *bits=half_bytes.bytes;
  assert(bits[0]==0x3e00&&bits[1]==0xc000&&bits[2]==0x8000&&bits[3]==0x7c00&&bits[4]==0xfc00);
  assert((bits[5]&0x7fff)>0x7c00&&(bits[5]&0x8000)==0);
  assert((bits[6]&0x7fff)>0x7c00&&(bits[6]&0x8000));
  assert(bits[7]==0x0001&&bits[8]==0x3c01&&bits[9]==0x3c01);
  double half_overflow[]={1.0,2.0,3.0,65520.0};
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n4\n\n",half],
          [NSData dataWithBytes:half_overflow length:sizeof(half_overflow)],YES);
  NSData *half_unchanged=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n10\n\n",half],nil,NO);
  assert([half_unchanged isEqualToData:half_bytes]);
  close_handle(half);
}
static void split_binary_bits(NSString *format,const double *values,
                               const uint64_t *expected,size_t count,unsigned width) {
  uint64_t handles[]={number([NSString stringWithFormat:@"buffer_new\n%@\n%zu\n\n",format,count],nil),
                      number([NSString stringWithFormat:@"buffer_new\n%@\n%zu\n\n",format,count],nil)};
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n%zu\n\n",handles[0],count],
          [NSData dataWithBytes:values length:count*8],NO);
  uint8_t guarded[512];assert(count*8+2<=sizeof(guarded));memset(guarded,0xa5,sizeof(guarded));
  memcpy(guarded+1,values,count*8);
  NSMutableData *header=[[[NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n%zu\n\n",handles[1],count]
      dataUsingEncoding:NSASCIIStringEncoding] mutableCopy];
  NSData *original_header=[header copy];
  request_f64_bytes(header.bytes,header.length,guarded+1,count,NO);
  assert([header isEqualToData:original_header]&&memcmp(guarded+1,values,count*8)==0&&guarded[0]==0xa5&&guarded[count*8+1]==0xa5);++checks;
  // Neither borrowed span may be referenced after return.
  memset(header.mutableBytes,0,header.length);memset(guarded+1,0,count*8);
  NSData *copied=nil;
  const uint64_t exponent=width==2?0x7c00:0x7f800000;
  const uint64_t fraction=width==2?0x03ff:0x007fffff;
  const uint64_t sign=width==2?0x8000:0x80000000;
  for(unsigned route=0;route<2;++route) {
    NSData *actual=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n%zu\n\n",handles[route],count],nil,NO);
    assert(actual.length==count*width);
    if(route==0) copied=actual;else { assert([actual isEqualToData:copied]);++checks; }
    for(size_t index=0;index<count;++index) {
      uint64_t bits=0;memcpy(&bits,(const uint8_t *)actual.bytes+index*width,width);
      if((expected[index]&exponent)==exponent&&(expected[index]&fraction))
        assert((bits&exponent)==exponent&&(bits&fraction)&&(bits&sign)==(expected[index]&sign));
      else assert(bits==expected[index]);
      ++checks;
    }
  }
  double overflow[32];assert(count<=32);for(size_t i=0;i<count;++i) overflow[i]=2;
  overflow[count-1]=width==2?65520.0:DBL_MAX;
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n%zu\n\n",handles[1],count],overflow,count,YES);
  NSData *unchanged=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n%zu\n\n",handles[1],count],nil,NO);
  assert([unchanged isEqualToData:copied]);++checks;
  close_handle(handles[0]);close_handle(handles[1]);
}
static void split_upload_controls(void) {
  const double floats[]={0.0,-0.0,0.1,
    1.0+0x1p-24,1.0+0x1p-24+0x1p-52,1.0+0x1p-24-0x1p-52,
    1.0+3*0x1p-24,1.0+3*0x1p-24-0x1p-52,1.0+3*0x1p-24+0x1p-52,
    0x1p-149,0x1p-150,0x1p-150+0x1p-202,
    0x1p-126-0x1p-149,0x1p-126,FLT_MAX,-FLT_MAX,
    INFINITY,-INFINITY,NAN,-NAN,3.409866069387818e33};
  const uint64_t float_bits[]={0,0x80000000,0x3dcccccd,
    0x3f800000,0x3f800001,0x3f800000,0x3f800002,0x3f800001,0x3f800002,
    1,0,1,0x007fffff,0x00800000,0x7f7fffff,0xff7fffff,
    0x7f800000,0xff800000,0x7fc00000,0xffc00000,0x77281e90};
  split_binary_bits(@"f32",floats,float_bits,sizeof(floats)/sizeof(*floats),4);
  const double halves[]={0.0,-0.0,1.5,-2.0,INFINITY,-INFINITY,NAN,-NAN,
    1.00048828125,1.00048828125+0x1p-40,1.00146484375,1.00146484375-0x1p-40,
    0x1p-24,0x1p-25,0x1p-25+0x1p-65,0x1p-25-0x1p-65,65504.0,-65504.0};
  const uint64_t half_bits[]={0,0x8000,0x3e00,0xc000,0x7c00,0xfc00,0x7e00,0xfe00,
    0x3c00,0x3c01,0x3c02,0x3c01,1,0,1,0,0x7bff,0xfbff};
  split_binary_bits(@"f16",halves,half_bits,sizeof(halves)/sizeof(*halves),2);

  uint64_t target=number(@"buffer_new\nf32\n4\n\n",nil);
  uint64_t integer=number(@"buffer_new\nu64\n4\n\n",nil),queue=number(@"queue_new\n\n",nil);
  double values[]={1.5,2.5};
  NSString *valid=[NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n1\n\n",target];
  NSData *header=[valid dataUsingEncoding:NSASCIIStringEncoding];
  NSData *before=request(@"stats\n\n",nil,NO);
  request_f64_bytes(NULL,0,NULL,0,YES);
  request_f64_bytes(NULL,7,(const uint8_t *)values,1,YES);
  request_f64_bytes((const uint8_t *)1,32769,NULL,0,YES);
  request_f64_bytes(header.bytes,header.length,(const uint8_t *)1,SIZE_MAX/8+1,YES);
  request_f64_bytes(header.bytes,header.length,NULL,1,YES);
  void *reply=NULL;size_t size=0;
  assert(thea_metal_compute_f64(header.bytes,header.length,(const uint8_t *)values,1,NULL,&size)==1);++checks;
  assert(thea_metal_compute_f64(header.bytes,header.length,(const uint8_t *)values,1,&reply,NULL)==1);++checks;
  const NSString *invalid[]={@"",@"stats\n\n",@"queue_new\n\n",@"buffer_new\nf32\n1\n\n",
    @"buffer_upload_text\n1\n0\n1\n\n",@"buffer_upload_f64\n\n",
    @"buffer_upload_f64\r\n\n",@"buffer_upload_f64\n1\n0\n1\n"};
  for(unsigned i=0;i<sizeof(invalid)/sizeof(*invalid);++i) request_f64((NSString *)invalid[i],values,1,YES);
  NSString *bad_arguments[]={
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n-1\n1\n\n",target],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n-1\n\n",target],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n18446744073709551616\n\n",target],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n4\n1\n\n",target],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n1\nextra\n\n",target],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n2\n\n",target],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n1\n\n",integer],
    [NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n1\n\n",queue]};
  for(unsigned i=0;i<sizeof(bad_arguments)/sizeof(*bad_arguments);++i) request_f64(bad_arguments[i],values,1,YES);
  request_f64(valid,values,2,YES);request_f64(valid,NULL,0,YES);
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n0\n\n",target],values,1,YES);
  NSMutableData *attached=[header mutableCopy];uint8_t zero=0;[attached appendBytes:&zero length:1];
  request_f64_bytes(attached.bytes,attached.length,(const uint8_t *)values,1,YES);
  const uint8_t embedded[]={'b',0,'\n','\n'};
  request_f64_bytes(embedded,sizeof(embedded),(const uint8_t *)values,1,YES);
  request_f64([@"buffer_upload_f64" stringByPaddingToLength:514 withString:@"x" startingAtIndex:0],values,1,YES);
  NSMutableString *many=[@"buffer_upload_f64\n" mutableCopy];
  for(unsigned i=0;i<260;++i) [many appendString:@"1\n"];[many appendString:@"\n"];
  request_f64(many,values,1,YES);
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n4\n0\n\n",target],NULL,0,NO);
  NSData *after=request(@"stats\n\n",nil,NO);assert([before isEqualToData:after]);++checks;
  close_handle(target);request_f64(valid,values,1,YES);close_handle(integer);close_handle(queue);
  uint64_t empty=number(@"buffer_new\nf16\n0\n\n",nil);
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n0\n\n",empty],NULL,0,NO);close_handle(empty);
}
int main(int argc,char **argv) { @autoreleasepool {
  assert(argc==2);
  NSData *library=[NSData dataWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]]; assert(library);
  NSData *info=request(@"device_info\n\n",nil,NO); assert(info.length);
  fprintf(stdout,"DEVICE_INFO_BEGIN\n%.*sDEVICE_INFO_END\n",(int)info.length,(const char *)info.bytes);
  protocol_errors();
  binary_upload_controls();
  split_upload_controls();
  uint64_t q=number(@"queue_new\n\n",nil), q2=number(@"queue_new\n\n",nil);
  uint64_t p=number(@"pipeline_new\ntransform\n\n",library);
  uint64_t p2=number(@"pipeline_new\ntransform\n\n",library); close_handle(p2);
  for(unsigned pass=0;pass<48;++pass) {
    float input[128]; for(unsigned i=0;i<128;++i) input[i]=(float)i;
    uint64_t a=number(@"buffer_new\nf32\n128\n\n",pass%2?nil:[NSData dataWithBytes:input length:sizeof(input)]);
    if(pass%2) {
      double binary_input[128]; for(unsigned i=0;i<128;++i) binary_input[i]=(double)i;
      if(pass%4==3) request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n128\n\n",a],binary_input,128,NO);
      else request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n128\n\n",a],
                   [NSData dataWithBytes:binary_input length:sizeof(binary_input)],NO);
      memset(binary_input,0,sizeof(binary_input));
    }
    uint64_t b=number(@"buffer_new\nf32\n128\n\n",nil);
    uint64_t c=number(@"buffer_new\nf32\n128\n\n",nil);
    uint64_t first=submit(p,q,a,b,0), second=submit(p,q2,b,c,first);
    close_handle(a); close_handle(b); close_handle(first);
    request([NSString stringWithFormat:@"command_wait\n%llu\n\n",second],nil,NO);
    NSData *output=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n128\n\n",c],nil,NO);
    assert(output.length==sizeof(input)); const float *values=output.bytes;
    for(unsigned i=0;i<128;++i) assert(values[i]==4*(float)i+9);
    number([NSString stringWithFormat:@"command_elapsed\n%llu\n\n",second],nil);
    close_handle(c); close_handle(second);
  }
  uint64_t half=number(@"buffer_new\nf16\n4\n\n",nil);
  request([NSString stringWithFormat:@"buffer_upload_text\n%llu\n0\n4\n\n",half],
          [@"1.5\n-2\n0.00006103515625\n65504\n" dataUsingEncoding:NSASCIIStringEncoding],NO);
  NSData *halftext=request([NSString stringWithFormat:@"buffer_download_text\n%llu\n0\n4\n\n",half],nil,NO);
  NSString *halfstring=[[NSString alloc] initWithData:halftext encoding:NSASCIIStringEncoding];
  assert([halfstring isEqualToString:@"1.5\n-2\n6.103515625e-05\n65504\n"]);
  request([NSString stringWithFormat:@"buffer_upload_text\n%llu\n0\n1\n\n",half],
          [@"65520\n" dataUsingEncoding:NSASCIIStringEncoding],YES);
  NSData *halfwide=request([NSString stringWithFormat:@"buffer_download_f64\n%llu\n1\n3\n\n",half],nil,NO);
  const double expectedWide[] = {-2.0, 0x1p-14, 65504.0};
  assert(halfwide.length==sizeof(expectedWide) && !memcmp(halfwide.bytes,expectedWide,sizeof(expectedWide)));
  request([NSString stringWithFormat:@"buffer_download_f64\n%llu\n1\n4\n\n",half],nil,YES);
  uint64_t bytes_only=number(@"buffer_new\nu8\n2\n\n",nil);
  request([NSString stringWithFormat:@"buffer_download_f64\n%llu\n0\n2\n\n",bytes_only],nil,YES);
  close_handle(bytes_only);
  const NSString *float_errors[] = {@" 1\n",@"1 \n",@"0x1p0\n",@"1e\n",@"1e100\n",@"1\n2\n",@"1"};
  for(unsigned i=0;i<sizeof(float_errors)/sizeof(*float_errors);++i)
    request([NSString stringWithFormat:@"buffer_upload_text\n%llu\n0\n1\n\n",half],
      [(NSString *)float_errors[i] dataUsingEncoding:NSASCIIStringEncoding],YES);
  NSData *unchanged=request([NSString stringWithFormat:@"buffer_download_text\n%llu\n0\n4\n\n",half],nil,NO);
  assert([unchanged isEqualToData:halftext]);
  uint64_t specials=number(@"buffer_new\nf32\n6\n\n",nil);
  request([NSString stringWithFormat:@"buffer_upload_text\n%llu\n0\n6\n\n",specials],
    [@"+nan\n-nan\ninf\n-inf\n-0\n0\n" dataUsingEncoding:NSASCIIStringEncoding],NO);
  NSData *special_text=request([NSString stringWithFormat:@"buffer_download_text\n%llu\n0\n6\n\n",specials],nil,NO);
  NSString *special_string=[[NSString alloc] initWithData:special_text encoding:NSASCIIStringEncoding];
  assert([special_string isEqualToString:@"nan\n-nan\ninf\n-inf\n-0\n0\n"]);
  close_handle(specials);
  float original_floats[]={0.1f,-0.125f,FLT_MAX,FLT_TRUE_MIN};
  uint64_t widened=number(@"buffer_new\nf32\n4\n\n",[NSData dataWithBytes:original_floats length:sizeof(original_floats)]);
  NSData *widened_text=request([NSString stringWithFormat:@"buffer_download_text\n%llu\n0\n4\n\n",widened],nil,NO);
  NSString *widened_string=[[NSString alloc] initWithData:widened_text encoding:NSASCIIStringEncoding];
  NSArray<NSString *> *widened_values=[widened_string componentsSeparatedByString:@"\n"];
  assert(widened_values.count==5);
  for(unsigned i=0;i<4;++i) assert(strtod(widened_values[i].UTF8String,NULL)==(double)original_floats[i]);
  close_handle(widened);
  uint64_t half_ties=number(@"buffer_new\nf16\n2\n\n",nil);
  char half_lines[128];
  snprintf(half_lines,sizeof(half_lines),"%.17g\n%.17g\n",
           1.00048828125+0x1p-40,1.00146484375-0x1p-40);
  request([NSString stringWithFormat:@"buffer_upload_text\n%llu\n0\n2\n\n",half_ties],
          [NSData dataWithBytes:half_lines length:strlen(half_lines)],NO);
  NSData *half_tie_bytes=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n2\n\n",half_ties],nil,NO);
  assert(((const uint16_t *)half_tie_bytes.bytes)[0]==0x3c01&&((const uint16_t *)half_tie_bytes.bytes)[1]==0x3c01);
  close_handle(half_ties);
  uint64_t float_tie=number(@"buffer_new\nf32\n1\n\n",nil);
  request([NSString stringWithFormat:@"buffer_upload_text\n%llu\n0\n1\n\n",float_tie],
    [@"3.4098660693878179e+33\n" dataUsingEncoding:NSASCIIStringEncoding],NO);
  NSData *float_tie_bytes=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n1\n\n",float_tie],nil,NO);
  assert(*(const uint32_t *)float_tie_bytes.bytes==0x77281e90);
  close_handle(float_tie);
  request([NSString stringWithFormat:@"buffer_read_raw\n%llu\n8\n1\n\n",half],nil,YES);
  uint64_t integer=number(@"buffer_new\nu32\n2\n\n",nil);
  uint8_t raw[]={7,8,9};
  request([NSString stringWithFormat:@"buffer_write_raw\n%llu\n1\n3\n\n",integer],
    [NSData dataWithBytes:raw length:3],NO);
  NSData *rawout=request([NSString stringWithFormat:@"buffer_read_raw\n%llu\n0\n8\n\n",integer],nil,NO);
  const uint8_t *r=rawout.bytes; assert(r[0]==0&&r[1]==7&&r[2]==8&&r[3]==9&&r[4]==0);
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",integer],nil,YES);
  close_handle(integer); close_handle(half);
  request(@"buffer_new\nu32\n18446744073709551615\n\n",nil,YES);
  request(@"buffer_new\nf32\n1\nextra\n\n",nil,YES);
  request(@"buffer_new\nf32\n1\n\n",[NSData dataWithBytes:raw length:3],YES);
  request(@"stats\n\nX",nil,YES);
  request(@"stats\r\n\n",nil,YES);
  request(@"stats\n",nil,YES);
  request(@"release\n0\n\n",nil,YES);
  // Device errors poison all participating buffers. Only complete host
  // replacement can make a buffer a valid result or a new input again.
  uint64_t failure_pipeline=number(@"pipeline_new\nfail\n\n",library);
  uint64_t failed_source=number(@"buffer_new\nf32\n128\n\n",nil);
  uint64_t failed_output=number(@"buffer_new\nf32\n128\n\n",nil);
  uint64_t failed_command=submit(failure_pipeline,q,failed_source,failed_output,0);
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",failed_command],nil,YES);
  request([NSString stringWithFormat:@"command_poll\n%llu\n\n",failed_command],nil,YES);
  request([NSString stringWithFormat:@"command_elapsed\n%llu\n\n",failed_command],nil,YES);
  request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n128\n\n",failed_output],nil,YES);
  request([NSString stringWithFormat:@"buffer_write_raw\n%llu\n0\n3\n\n",failed_output],
    [NSData dataWithBytes:raw length:3],YES);
  double replacement_f64[128]={0};
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n1\n1\n\n",failed_source],
          [NSData dataWithBytes:replacement_f64 length:8],YES);
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n1\n1\n\n",failed_source],replacement_f64,1,YES);
  replacement_f64[127]=DBL_MAX;
  request([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n128\n\n",failed_source],
          [NSData dataWithBytes:replacement_f64 length:sizeof(replacement_f64)],YES);
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n128\n\n",failed_source],replacement_f64,128,YES);
  request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n128\n\n",failed_source],nil,YES);
  replacement_f64[127]=0;
  float replacement[128]={0};
  request_f64([NSString stringWithFormat:@"buffer_upload_f64\n%llu\n0\n128\n\n",failed_source],replacement_f64,128,NO);
  request([NSString stringWithFormat:@"buffer_upload\n%llu\n0\n128\n\n",failed_output],
    [NSData dataWithBytes:replacement length:sizeof(replacement)],NO);
  uint64_t recovered=submit(p,q,failed_source,failed_output,0);
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",recovered],nil,NO);
  NSData *recovered_bytes=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n128\n\n",failed_output],nil,NO);
  for(unsigned i=0;i<128;++i) assert(((const float *)recovered_bytes.bytes)[i]==3.0f);
  close_handle(recovered); close_handle(failed_command); close_handle(failed_output);
  close_handle(failed_source); close_handle(failure_pipeline);
  // Concurrent callers race allocation, registry lookup, typed transfers and
  // release while the completion queue remains independently active.
  dispatch_apply(4,dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^(size_t worker) {
    @autoreleasepool {
      for(unsigned iteration=0;iteration<64;++iteration) {
        uint64_t value=worker*1000+iteration;
        uint64_t buffer=number(@"buffer_new\nu64\n1\n\n",nil);
        request([NSString stringWithFormat:@"buffer_upload\n%llu\n0\n1\n\n",buffer],
          [NSData dataWithBytes:&value length:sizeof(value)],NO);
        NSData *read=request([NSString stringWithFormat:@"buffer_download\n%llu\n0\n1\n\n",buffer],nil,NO);
        assert(read.length==sizeof(value)&&*(const uint64_t *)read.bytes==value);
        close_handle(buffer);
      }
    }
  });
  uint64_t a=number(@"buffer_new\nf32\n128\n\n",nil), b=number(@"buffer_new\nf32\n128\n\n",nil);
  uint64_t last=submit(p,q,a,b,0); close_handle(a); close_handle(b); close_handle(p); close_handle(q); close_handle(q2);
  request([NSString stringWithFormat:@"command_wait\n%llu\n\n",last],nil,NO); close_handle(last);
  // A command with all public tokens closed must keep its SDK resources until
  // completion and then disappear from the pending owner set automatically.
  for(unsigned iteration=0;iteration<16;++iteration) {
    uint64_t owned_queue=number(@"queue_new\n\n",nil);
    uint64_t owned_pipeline=number(@"pipeline_new\ntransform\n\n",library);
    uint64_t left=number(@"buffer_new\nf32\n128\n\n",nil);
    uint64_t right=number(@"buffer_new\nf32\n128\n\n",nil);
    uint64_t command=submit(owned_pipeline,owned_queue,left,right,0);
    close_handle(left); close_handle(right); close_handle(owned_pipeline);
    close_handle(owned_queue); close_handle(command);
  }
  BOOL drained=NO;
  for(unsigned attempt=0;attempt<1000;++attempt) {
    NSData *data=request(@"stats\n\n",nil,NO);
    NSString *state=[[NSString alloc] initWithData:data encoding:NSASCIIStringEncoding];
    if([state containsString:@"pending=0\n"]) { drained=YES; break; }
    usleep(1000);
  }
  assert(drained);
  // Distinct entries fill and evict the bounded pipeline cache, while all
  // temporary public handles close independently of cached SDK ownership.
  for(unsigned entry=0;entry<20;++entry) {
    uint64_t cached=number([NSString stringWithFormat:@"pipeline_new\ncache_%u\n\n",entry],library);
    close_handle(cached);
  }
  NSData *stats=request(@"stats\n\n",nil,NO);
  NSString *text=[[NSString alloc] initWithData:stats encoding:NSASCIIStringEncoding];
  assert([text containsString:@"handles=0\n"]&&[text containsString:@"pending=0\n"]&&[text containsString:@"live_buffer_bytes=0\n"]);
  assert([text containsString:@"pipeline_cache=16\n"]);
  fprintf(stdout,"PASS %u SDK controls; %s",checks,text.UTF8String);
} }
