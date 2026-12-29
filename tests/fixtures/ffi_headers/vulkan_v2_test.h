#ifndef THEA_VULKAN_V2_TEST_H
#define THEA_VULKAN_V2_TEST_H

#include <stddef.h>
#include <stdint.h>

#if defined(_WIN32)
#define VKAPI_ATTR
#define VKAPI_CALL __stdcall
#define VKAPI_PTR VKAPI_CALL
#else
#define VKAPI_ATTR
#define VKAPI_CALL
#define VKAPI_PTR
#endif

#define VK_TRUE 1U
#define VK_FALSE 0U
#define VK_WHOLE_SIZE (~0ULL)
#define VK_MAX_PHYSICAL_DEVICE_NAME_SIZE 256U
#define VK_UUID_SIZE 16U
#define VK_MAX_MEMORY_TYPES 32U
#define VK_MAKE_API_VERSION(variant, major, minor, patch) ((((uint32_t)(variant)) << 29U) | (((uint32_t)(major)) << 22U) | (((uint32_t)(minor)) << 12U) | ((uint32_t)(patch)))
#define VK_API_VERSION_1_0 VK_MAKE_API_VERSION(0, 1, 0, 0)
#define VK_API_VERSION_1_3 VK_MAKE_API_VERSION(0, 1, 3, 0)
#define VK_QUEUE_GRAPHICS_BIT 0x00000001U
#define VK_QUEUE_COMPUTE_BIT  0x00000002U
#define VK_QUEUE_TRANSFER_BIT 0x00000004U
#define VK_QUEUE_ALL_MASK (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT | VK_QUEUE_TRANSFER_BIT)

typedef uint32_t VkFlags;
typedef uint32_t VkBool32;
typedef uint64_t VkDeviceSize;
typedef struct VkInstance_T* VkInstance;
typedef struct VkPhysicalDevice_T* VkPhysicalDevice;
typedef struct VkDevice_T* VkDevice;

typedef enum VkResult {
    VK_SUCCESS = 0,
    VK_NOT_READY = 1,
    VK_TIMEOUT = 2,
    VK_INCOMPLETE = 5,
    VK_ERROR_OUT_OF_HOST_MEMORY = -1,
    VK_ERROR_OUT_OF_DEVICE_MEMORY = -2,
    VK_ERROR_INITIALIZATION_FAILED = -3,
    VK_ERROR_DEVICE_LOST = -4,
    VK_RESULT_MAX_ENUM = 0x7FFFFFFF
} VkResult;

typedef enum VkStructureType {
    VK_STRUCTURE_TYPE_APPLICATION_INFO = 0,
    VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO = 1,
    VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO = 2,
    VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO = 3,
    VK_STRUCTURE_TYPE_SUBMIT_INFO = 4,
    VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO = 43
} VkStructureType;

typedef enum VkPhysicalDeviceType {
    VK_PHYSICAL_DEVICE_TYPE_OTHER = 0,
    VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU = 1,
    VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU = 2,
    VK_PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU = 3,
    VK_PHYSICAL_DEVICE_TYPE_CPU = 4
} VkPhysicalDeviceType;

typedef enum VkFormat {
    VK_FORMAT_UNDEFINED = 0,
    VK_FORMAT_R8G8B8A8_UNORM = 37,
    VK_FORMAT_B8G8R8A8_SRGB = 50,
    VK_FORMAT_D32_SFLOAT = 126
} VkFormat;

typedef enum VkImageLayout {
    VK_IMAGE_LAYOUT_UNDEFINED = 0,
    VK_IMAGE_LAYOUT_GENERAL = 1,
    VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL = 2
} VkImageLayout;

typedef enum VkQueueFlagBits {
    VK_QUEUE_FLAG_GRAPHICS = 0x00000001,
    VK_QUEUE_FLAG_COMPUTE = 0x00000002,
    VK_QUEUE_FLAG_TRANSFER = 0x00000004
} VkQueueFlagBits;

/* Many extra enums to prove single-pass AST extraction (ZERO subprocess-per-enum storm!) */
typedef enum VkDummyEnum0 { VK_D0_A = 0, VK_D0_B = 1 } VkDummyEnum0;
typedef enum VkDummyEnum1 { VK_D1_A = 0, VK_D1_B = 1 } VkDummyEnum1;
typedef enum VkDummyEnum2 { VK_D2_A = 0, VK_D2_B = 1 } VkDummyEnum2;
typedef enum VkDummyEnum3 { VK_D3_A = 0, VK_D3_B = 1 } VkDummyEnum3;
typedef enum VkDummyEnum4 { VK_D4_A = 0, VK_D4_B = 1 } VkDummyEnum4;
typedef enum VkDummyEnum5 { VK_D5_A = 0, VK_D5_B = 1 } VkDummyEnum5;
typedef enum VkDummyEnum6 { VK_D6_A = 0, VK_D6_B = 1 } VkDummyEnum6;
typedef enum VkDummyEnum7 { VK_D7_A = 0, VK_D7_B = 1 } VkDummyEnum7;
typedef enum VkDummyEnum8 { VK_D8_A = 0, VK_D8_B = 1 } VkDummyEnum8;
typedef enum VkDummyEnum9 { VK_D9_A = 0, VK_D9_B = 1 } VkDummyEnum9;
typedef enum VkDummyEnum10 { VK_D10_A = 0, VK_D10_B = 1 } VkDummyEnum10;
typedef enum VkDummyEnum11 { VK_D11_A = 0, VK_D11_B = 1 } VkDummyEnum11;
typedef enum VkDummyEnum12 { VK_D12_A = 0, VK_D12_B = 1 } VkDummyEnum12;
typedef enum VkDummyEnum13 { VK_D13_A = 0, VK_D13_B = 1 } VkDummyEnum13;
typedef enum VkDummyEnum14 { VK_D14_A = 0, VK_D14_B = 1 } VkDummyEnum14;
typedef enum VkDummyEnum15 { VK_D15_A = 0, VK_D15_B = 1 } VkDummyEnum15;

typedef struct VkApplicationInfo {
    VkStructureType sType;
    const void*     pNext;
    const char*     pApplicationName;
    uint32_t        applicationVersion;
    const char*     pEngineName;
    uint32_t        engineVersion;
    uint32_t        apiVersion;
} VkApplicationInfo;

typedef struct VkInstanceCreateInfo {
    VkStructureType          sType;
    const void*              pNext;
    VkFlags                  flags;
    const VkApplicationInfo* pApplicationInfo;
    uint32_t                 enabledLayerCount;
    const char* const*       ppEnabledLayerNames;
    uint32_t                 enabledExtensionCount;
    const char* const*       ppEnabledExtensionNames;
} VkInstanceCreateInfo;

typedef struct VkPhysicalDeviceProperties {
    uint32_t             apiVersion;
    uint32_t             driverVersion;
    uint32_t             vendorID;
    uint32_t             deviceID;
    VkPhysicalDeviceType deviceType;
    char                 deviceName[VK_MAX_PHYSICAL_DEVICE_NAME_SIZE];
    uint8_t              pipelineCacheUUID[VK_UUID_SIZE];
} VkPhysicalDeviceProperties;

typedef struct VkMemoryType {
    VkFlags  propertyFlags;
    uint32_t heapIndex;
} VkMemoryType;

typedef struct VkPhysicalDeviceMemoryProperties {
    uint32_t     memoryTypeCount;
    VkMemoryType memoryTypes[VK_MAX_MEMORY_TYPES];
    uint32_t     memoryHeapCount;
} VkPhysicalDeviceMemoryProperties;

typedef union VkClearColorValue {
    float    float32[4];
    int32_t  int32[4];
    uint32_t uint32[4];
} VkClearColorValue;

typedef struct VkClearDepthStencilValue {
    float    depth;
    uint32_t stencil;
} VkClearDepthStencilValue;

typedef union VkClearValue {
    VkClearColorValue        color;
    VkClearDepthStencilValue depthStencil;
} VkClearValue;

/* Windows LLP64 long check (sizeof(long) == 4 on Win64 vs 8 on LP64) */
typedef struct Win32Llp64Check {
    long          win_long;
    unsigned long win_ulong;
    int64_t       i64_val;
} Win32Llp64Check;

typedef void (VKAPI_PTR *PFN_vkVoidFunction)(void);
typedef PFN_vkVoidFunction (VKAPI_PTR *PFN_vkGetInstanceProcAddr)(VkInstance instance, const char* pName);
typedef VkResult (VKAPI_PTR *PFN_vkEnumerateInstanceVersion)(uint32_t* pApiVersion);
typedef VkResult (VKAPI_PTR *PFN_vkCreateInstance)(const VkInstanceCreateInfo* pCreateInfo, const void* pAllocator, VkInstance* pInstance);
typedef void (VKAPI_PTR *PFN_vkGetPhysicalDeviceProperties)(VkPhysicalDevice physicalDevice, VkPhysicalDeviceProperties* pProperties);

VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vkGetInstanceProcAddr(VkInstance instance, const char* pName);
VKAPI_ATTR VkResult VKAPI_CALL vkEnumerateInstanceVersion(uint32_t* pApiVersion);
VKAPI_ATTR VkResult VKAPI_CALL vkCreateInstance(const VkInstanceCreateInfo* pCreateInfo, const void* pAllocator, VkInstance* pInstance);
VKAPI_ATTR void VKAPI_CALL vkGetPhysicalDeviceProperties(VkPhysicalDevice physicalDevice, VkPhysicalDeviceProperties* pProperties);
VKAPI_ATTR VkResult VKAPI_CALL vkSetClearValue(VkClearValue clearValue, VkDummyEnum0 e0, VkDummyEnum1 e1, VkDummyEnum2 e2, VkDummyEnum3 e3, VkDummyEnum4 e4, VkDummyEnum5 e5, VkDummyEnum6 e6, VkDummyEnum7 e7, VkDummyEnum8 e8, VkDummyEnum9 e9, VkDummyEnum10 e10, VkDummyEnum11 e11, VkDummyEnum12 e12, VkDummyEnum13 e13, VkDummyEnum14 e14, VkDummyEnum15 e15);
VKAPI_ATTR long VKAPI_CALL vkWinLongRoundtrip(long v, unsigned long u);

#endif
