/* A bounded libcurl write sink. Thea owns the request and all lifetimes;
 * this adapter exists because a C callback must not enter Thea or trigger GC. */
#include <curl/curl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

struct thea_http_buffer {
    unsigned char *data;
    size_t length, capacity, limit;
    int32_t error; /* 1: response limit, 2: allocation/overflow */
};

static size_t thea_http_write(char *source, size_t width, size_t count, void *user) {
    struct thea_http_buffer *buffer = user;
    if (width != 0 && count > SIZE_MAX / width) {
        buffer->error = 2;
        return 0;
    }
    size_t bytes = width * count;
    if (bytes > buffer->limit - buffer->length) {
        buffer->error = 1;
        return 0;
    }
    size_t needed = buffer->length + bytes;
    if (needed > buffer->capacity) {
        size_t capacity = buffer->capacity ? buffer->capacity : 4096;
        if (capacity > buffer->limit) capacity = buffer->limit;
        while (capacity < needed) {
            capacity = capacity > buffer->limit / 2 ? buffer->limit : capacity * 2;
        }
        unsigned char *data = realloc(buffer->data, capacity);
        if (!data) { buffer->error = 2; return 0; }
        buffer->data = data;
        buffer->capacity = capacity;
    }
    if (bytes) memcpy(buffer->data + buffer->length, source, bytes);
    buffer->length = needed;
    return bytes;
}

void *thea_http_buffer_new(uint64_t limit) {
    if (limit > UINT64_C(67108864)) return NULL;
    struct thea_http_buffer *buffer = calloc(1, sizeof(*buffer));
    if (buffer) buffer->limit = (size_t)limit;
    return buffer;
}

int32_t thea_http_buffer_attach(void *handle, void *buffer) {
    CURLcode code = curl_easy_setopt(handle, CURLOPT_WRITEFUNCTION, thea_http_write);
    if (code == CURLE_OK) code = curl_easy_setopt(handle, CURLOPT_WRITEDATA, buffer);
    return (int32_t)code;
}

void *thea_http_buffer_data(void *opaque) {
    return ((struct thea_http_buffer *)opaque)->data;
}
int64_t thea_http_buffer_size(void *opaque) {
    return (int64_t)((struct thea_http_buffer *)opaque)->length;
}
int32_t thea_http_buffer_error(void *opaque) {
    return ((struct thea_http_buffer *)opaque)->error;
}
void thea_http_buffer_free(void *opaque) {
    struct thea_http_buffer *buffer = opaque;
    if (buffer) { free(buffer->data); free(buffer); }
}
