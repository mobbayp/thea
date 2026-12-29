#include <metal_stdlib>
using namespace metal;
struct Metadata { ulong version,buffer_count,shared_bytes; ulong bytes[24],counts[24],formats[24]; };
struct Constants { long integers[32]; float floats[32]; ulong integer_count,float_count; };
kernel void transform(device uchar *source [[buffer(0)]],device uchar *result [[buffer(1)]],
 constant Metadata &m [[buffer(24)]],device atomic_uint *error [[buffer(25)]],
 constant Constants &c [[buffer(26)]],threadgroup uchar *scratch [[threadgroup(0)]],
 uint3 index [[thread_position_in_grid]],uint3 local [[thread_position_in_threadgroup]]) {
 if(m.version!=1||m.buffer_count<2||m.formats[0]!=7||m.formats[1]!=7||index.x>=m.counts[0]||index.x>=m.counts[1]||c.integer_count<1||c.float_count<1) {
   atomic_store_explicit(error,1u,memory_order_relaxed); return;
 }
 threadgroup float *shared=(threadgroup float *)scratch;
 shared[local.x]=((device float *)source)[index.x];
 threadgroup_barrier(mem_flags::mem_threadgroup);
 ((device float *)result)[index.x]=shared[local.x]*c.floats[0]+float(c.integers[0]);
}

kernel void fail(device uchar *source [[buffer(0)]],device uchar *result [[buffer(1)]],
 constant Metadata &m [[buffer(24)]],device atomic_uint *error [[buffer(25)]],
 constant Constants &c [[buffer(26)]],threadgroup uchar *scratch [[threadgroup(0)]],
 uint3 index [[thread_position_in_grid]]) {
 if(index.x==0) {
   result[0]=source[0];
   atomic_store_explicit(error,7u,memory_order_relaxed);
 }
}

// Separate entry identities exercise pipeline cache eviction without changing
// the tested compute ABI or relying on unstable library binary modifications.
kernel void cache_0() {}
kernel void cache_1() {}
kernel void cache_2() {}
kernel void cache_3() {}
kernel void cache_4() {}
kernel void cache_5() {}
kernel void cache_6() {}
kernel void cache_7() {}
kernel void cache_8() {}
kernel void cache_9() {}
kernel void cache_10() {}
kernel void cache_11() {}
kernel void cache_12() {}
kernel void cache_13() {}
kernel void cache_14() {}
kernel void cache_15() {}
kernel void cache_16() {}
kernel void cache_17() {}
kernel void cache_18() {}
kernel void cache_19() {}
