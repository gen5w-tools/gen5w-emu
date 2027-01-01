/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Vulkan lowering of the same Bifrost compute subset as Metal. */
#define VK_NO_PROTOTYPES
#include <vulkan/vulkan.h>
#include <gmodule.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "gen5w-gpu-metal.h"
#include "gen5w-gpu-vulkan-spirv.h"

#define VK_DEVICE_FUNCTIONS(F) \
    F(vkGetDeviceQueue) \
    F(vkDeviceWaitIdle) \
    F(vkCreateBuffer) \
    F(vkDestroyBuffer) \
    F(vkGetBufferMemoryRequirements) \
    F(vkAllocateMemory) \
    F(vkFreeMemory) \
    F(vkBindBufferMemory) \
    F(vkMapMemory) \
    F(vkCreateShaderModule) \
    F(vkDestroyShaderModule) \
    F(vkCreateDescriptorSetLayout) \
    F(vkDestroyDescriptorSetLayout) \
    F(vkCreatePipelineLayout) \
    F(vkDestroyPipelineLayout) \
    F(vkCreateComputePipelines) \
    F(vkDestroyPipeline) \
    F(vkCreateDescriptorPool) \
    F(vkDestroyDescriptorPool) \
    F(vkAllocateDescriptorSets) \
    F(vkUpdateDescriptorSets) \
    F(vkCreateCommandPool) \
    F(vkDestroyCommandPool) \
    F(vkAllocateCommandBuffers) \
    F(vkBeginCommandBuffer) \
    F(vkEndCommandBuffer) \
    F(vkCmdBindPipeline) \
    F(vkCmdBindDescriptorSets) \
    F(vkCmdDispatch) \
    F(vkCmdPipelineBarrier) \
    F(vkQueueSubmit) \
    F(vkWaitForFences) \
    F(vkResetFences) \
    F(vkResetCommandBuffer) \
    F(vkCreateFence) \
    F(vkDestroyFence)

typedef struct GPUVulkanBuffer {
    VkBuffer buffer;
    VkDeviceMemory memory;
    void *map;
    size_t size;
    bool cached;
} GPUVulkanBuffer;

enum {
    IMAGE, CLEAR_ROW, DRAW_UNIFORM, STATS, TEXTURE, AXES, TILES, LOOKUP,
    FRAGMENT_UNIFORM, VARYINGS, OPS, CONSTANTS, TRIANGLES, NUM_BUFFERS,
};

struct GPUMetal {
    GModule *library;
    VkInstance instance;
    VkPhysicalDeviceMemoryProperties memory_props;
    VkDevice device;
    VkQueue queue;
    VkCommandPool commands;
    VkCommandBuffer command;
    VkFence fence;
    VkDescriptorPool descriptors;
    VkDescriptorSetLayout clear_layout, draw_layout, shade_layout;
    VkPipelineLayout clear_pipe_layout, draw_pipe_layout, shade_pipe_layout;
    VkPipeline clear_pipe, draw_pipe, shade_pipe;
    VkDescriptorSet clear_set, draw_set, shade_set;
    GPUVulkanBuffer buffers[NUM_BUFFERS];
    size_t clear_size;
    uint32_t clear_color;
    uint8_t *clear_host;
    bool failed;

    PFN_vkDestroyInstance vkDestroyInstance;
    PFN_vkDestroyDevice vkDestroyDevice;
#define DECLARE(name) PFN_##name name;
    VK_DEVICE_FUNCTIONS(DECLARE)
#undef DECLARE
};

static uint32_t find_memory(GPUMetal *metal, uint32_t bits)
{
    const VkMemoryPropertyFlags need =
        VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    uint32_t type = UINT32_MAX;
    int best = -1;
    for (uint32_t i = 0; i < metal->memory_props.memoryTypeCount; i++) {
        VkMemoryPropertyFlags flags = metal->memory_props.memoryTypes[i].propertyFlags;
        if (!(bits & (1u << i)) || (flags & need) != need) {
            continue;
        }
        bool local = flags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT;
        bool cached = flags & VK_MEMORY_PROPERTY_HOST_CACHED_BIT;
        int score = cached ? 2 + local : !local;
        if (score > best) {
            type = i;
            best = score;
        }
    }
    return type;
}

static void free_buffer(GPUMetal *metal, GPUVulkanBuffer *buffer)
{
    if (buffer->buffer) {
        metal->vkDestroyBuffer(metal->device, buffer->buffer, NULL);
    }
    if (buffer->memory) {
        metal->vkFreeMemory(metal->device, buffer->memory, NULL);
    }
    *buffer = (GPUVulkanBuffer){0};
}

static bool gpu_metal_buffer(GPUMetal *metal, GPUVulkanBuffer *buffer, size_t size)
{
    if (metal->failed) {
        return false;
    }
    if (buffer->size >= size && buffer->map) {
        return true;
    }
    free_buffer(metal, buffer);
    VkBufferCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO,
        .size = size,
        .usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_UNIFORM_BUFFER_BIT,
    };
    VkBuffer handle;
    if (metal->vkCreateBuffer(metal->device, &info, NULL, &handle) != VK_SUCCESS) {
        return false;
    }
    buffer->buffer = handle;
    VkMemoryRequirements req;
    metal->vkGetBufferMemoryRequirements(metal->device, handle, &req);
    uint32_t type = find_memory(metal, req.memoryTypeBits);
    if (type == UINT32_MAX) {
        goto fail;
    }
    VkMemoryAllocateInfo alloc = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
        .allocationSize = req.size,
        .memoryTypeIndex = type,
    };
    VkDeviceMemory memory;
    if (metal->vkAllocateMemory(metal->device, &alloc, NULL, &memory) != VK_SUCCESS) {
        goto fail;
    }
    buffer->memory = memory;
    if (metal->vkBindBufferMemory(metal->device, handle, memory, 0) != VK_SUCCESS ||
        metal->vkMapMemory(metal->device, memory, 0, size, 0, &buffer->map) != VK_SUCCESS) {
        goto fail;
    }
    buffer->size = size;
    buffer->cached = metal->memory_props.memoryTypes[type].propertyFlags &
                     VK_MEMORY_PROPERTY_HOST_CACHED_BIT;
    return true;

fail:
    free_buffer(metal, buffer);
    return false;
}

static VkShaderModule load_shader(GPUMetal *metal, const uint32_t *words, uint32_t count)
{
    VkShaderModuleCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
        .codeSize = count * 4,
        .pCode = words,
    };
    VkShaderModule module = VK_NULL_HANDLE;
    return metal->vkCreateShaderModule(metal->device, &info, NULL, &module) == VK_SUCCESS ?
           module : VK_NULL_HANDLE;
}

static bool make_layout(GPUMetal *metal, uint32_t count, const VkDescriptorType *types,
                        VkDescriptorSetLayout *layout)
{
    VkDescriptorSetLayoutBinding bindings[10];
    for (uint32_t i = 0; i < count; i++) {
        bindings[i] = (VkDescriptorSetLayoutBinding){
            .binding = i,
            .descriptorType = types[i],
            .descriptorCount = 1,
            .stageFlags = VK_SHADER_STAGE_COMPUTE_BIT,
        };
    }
    VkDescriptorSetLayoutCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
        .bindingCount = count,
        .pBindings = bindings,
    };
    return metal->vkCreateDescriptorSetLayout(metal->device, &info, NULL, layout) == VK_SUCCESS;
}

static bool make_pipeline(GPUMetal *metal, VkDescriptorSetLayout layout, VkPipelineLayout *pipe_layout,
                          VkPipeline *pipeline, const uint32_t *words, uint32_t count)
{
    VkPipelineLayoutCreateInfo layout_info = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
        .setLayoutCount = 1,
        .pSetLayouts = &layout,
    };
    if (metal->vkCreatePipelineLayout(metal->device, &layout_info, NULL, pipe_layout) != VK_SUCCESS) {
        return false;
    }
    VkShaderModule module = load_shader(metal, words, count);
    if (!module) {
        return false;
    }
    VkComputePipelineCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
        .stage = {
            .sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
            .stage = VK_SHADER_STAGE_COMPUTE_BIT,
            .module = module,
            .pName = "main",
        },
        .layout = *pipe_layout,
    };
    VkResult result = metal->vkCreateComputePipelines(metal->device, VK_NULL_HANDLE, 1,
                                                     &info, NULL, pipeline);
    metal->vkDestroyShaderModule(metal->device, module, NULL);
    return result == VK_SUCCESS;
}

static void write_buffer(GPUMetal *metal, VkDescriptorSet set, uint32_t binding,
                         VkDescriptorType type, unsigned buffer, size_t size)
{
    VkDescriptorBufferInfo info = { .buffer = metal->buffers[buffer].buffer, .range = size };
    VkWriteDescriptorSet write = {
        .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
        .dstSet = set,
        .dstBinding = binding,
        .descriptorCount = 1,
        .descriptorType = type,
        .pBufferInfo = &info,
    };
    metal->vkUpdateDescriptorSets(metal->device, 1, &write, 0, NULL);
}

static bool submit(GPUMetal *metal, VkPipeline pipeline, VkPipelineLayout layout,
                   VkDescriptorSet set, uint32_t x, uint32_t y)
{
    if (metal->vkResetCommandBuffer(metal->command, 0) != VK_SUCCESS) {
        return false;
    }
    VkCommandBufferBeginInfo begin = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
        .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT,
    };
    if (metal->vkBeginCommandBuffer(metal->command, &begin) != VK_SUCCESS) {
        return false;
    }
    metal->vkCmdBindPipeline(metal->command, VK_PIPELINE_BIND_POINT_COMPUTE, pipeline);
    metal->vkCmdBindDescriptorSets(metal->command, VK_PIPELINE_BIND_POINT_COMPUTE,
                                   layout, 0, 1, &set, 0, NULL);
    metal->vkCmdDispatch(metal->command, x, y, 1);
    VkMemoryBarrier barrier = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER,
        .srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
        .dstAccessMask = VK_ACCESS_HOST_READ_BIT,
    };
    metal->vkCmdPipelineBarrier(metal->command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                VK_PIPELINE_STAGE_HOST_BIT, 0, 1, &barrier, 0, NULL, 0, NULL);
    if (metal->vkEndCommandBuffer(metal->command) != VK_SUCCESS) {
        return false;
    }
    VkSubmitInfo submit_info = {
        .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
        .commandBufferCount = 1,
        .pCommandBuffers = &metal->command,
    };
    metal->failed =
        metal->vkQueueSubmit(metal->queue, 1, &submit_info, metal->fence) != VK_SUCCESS ||
        metal->vkWaitForFences(metal->device, 1, &metal->fence, VK_TRUE, UINT64_MAX) != VK_SUCCESS ||
        metal->vkResetFences(metal->device, 1, &metal->fence) != VK_SUCCESS;
    return !metal->failed;
}

void gpu_metal_destroy(GPUMetal *metal)
{
    if (!metal) {
        return;
    }
    if (metal->device) {
        if (metal->failed) {
            metal->vkDeviceWaitIdle(metal->device);
        }
#define DESTROY(name, field) \
        if (metal->field) { metal->name(metal->device, metal->field, NULL); }
        DESTROY(vkDestroyCommandPool, commands);
        DESTROY(vkDestroyFence, fence);
        DESTROY(vkDestroyDescriptorPool, descriptors);
        DESTROY(vkDestroyPipeline, clear_pipe);
        DESTROY(vkDestroyPipeline, draw_pipe);
        DESTROY(vkDestroyPipeline, shade_pipe);
        DESTROY(vkDestroyPipelineLayout, clear_pipe_layout);
        DESTROY(vkDestroyPipelineLayout, draw_pipe_layout);
        DESTROY(vkDestroyPipelineLayout, shade_pipe_layout);
        DESTROY(vkDestroyDescriptorSetLayout, clear_layout);
        DESTROY(vkDestroyDescriptorSetLayout, draw_layout);
        DESTROY(vkDestroyDescriptorSetLayout, shade_layout);
#undef DESTROY
        for (unsigned i = 0; i < NUM_BUFFERS; i++) {
            free_buffer(metal, &metal->buffers[i]);
        }
        metal->vkDestroyDevice(metal->device, NULL);
    }
    if (metal->instance) {
        metal->vkDestroyInstance(metal->instance, NULL);
    }
    if (metal->library) {
        g_module_close(metal->library);
    }
    free(metal->clear_host);
    free(metal);
}

static bool has_scalar_extension(VkPhysicalDevice physical,
                                 PFN_vkEnumerateDeviceExtensionProperties enumerate)
{
    uint32_t count;
    if (enumerate(physical, NULL, &count, NULL) != VK_SUCCESS || !count) {
        return false;
    }
    g_autofree VkExtensionProperties *extensions = g_try_new(VkExtensionProperties, count);
    if (!extensions || enumerate(physical, NULL, &count, extensions) != VK_SUCCESS) {
        return false;
    }
    for (uint32_t i = 0; i < count; i++) {
        if (!strcmp(extensions[i].extensionName, VK_EXT_SCALAR_BLOCK_LAYOUT_EXTENSION_NAME)) {
            return true;
        }
    }
    return false;
}

static bool open_device(GPUMetal *metal, uint32_t *queue_family)
{
    metal->library = g_module_open(GEN5W_VULKAN_LOADER, G_MODULE_BIND_LOCAL);
    if (!metal->library) {
        return false;
    }
    gpointer symbol;
    if (!g_module_symbol(metal->library, "vkGetInstanceProcAddr", &symbol) || !symbol) {
        return false;
    }
    PFN_vkGetInstanceProcAddr get_proc = (PFN_vkGetInstanceProcAddr)symbol;
    if (!g_module_symbol(metal->library, "vkDestroyInstance", &symbol) || !symbol) {
        return false;
    }
    metal->vkDestroyInstance = (PFN_vkDestroyInstance)symbol;

    PFN_vkEnumerateInstanceVersion get_version =
        (PFN_vkEnumerateInstanceVersion)get_proc(NULL, "vkEnumerateInstanceVersion");
    uint32_t api_version;
    if (!get_version || get_version(&api_version) != VK_SUCCESS ||
        api_version < VK_API_VERSION_1_1) {
        return false;
    }
    api_version = MIN(api_version, VK_API_VERSION_1_2);
    PFN_vkCreateInstance create_instance = (PFN_vkCreateInstance)get_proc(NULL, "vkCreateInstance");
    VkApplicationInfo app = {
        .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO,
        .apiVersion = api_version,
    };
    VkInstanceCreateInfo instance_info = {
        .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO,
        .pApplicationInfo = &app,
    };
    VkInstance instance;
    if (!create_instance || create_instance(&instance_info, NULL, &instance) != VK_SUCCESS) {
        return false;
    }
    metal->instance = instance;

#define LOAD_INSTANCE(name) \
    PFN_##name name = (PFN_##name)get_proc(instance, #name); \
    if (!name) { return false; }
    LOAD_INSTANCE(vkEnumeratePhysicalDevices)
    LOAD_INSTANCE(vkEnumerateDeviceExtensionProperties)
    LOAD_INSTANCE(vkGetPhysicalDeviceProperties)
    LOAD_INSTANCE(vkGetPhysicalDeviceQueueFamilyProperties)
    LOAD_INSTANCE(vkGetPhysicalDeviceMemoryProperties)
    LOAD_INSTANCE(vkGetPhysicalDeviceFeatures2)
    LOAD_INSTANCE(vkCreateDevice)
    LOAD_INSTANCE(vkGetDeviceProcAddr)
    LOAD_INSTANCE(vkDestroyDevice)
#undef LOAD_INSTANCE
    metal->vkDestroyDevice = vkDestroyDevice;

    uint32_t count;
    if (vkEnumeratePhysicalDevices(instance, &count, NULL) != VK_SUCCESS || !count) {
        return false;
    }
    g_autofree VkPhysicalDevice *devices = g_try_new(VkPhysicalDevice, count);
    if (!devices || vkEnumeratePhysicalDevices(instance, &count, devices) != VK_SUCCESS) {
        return false;
    }

    VkPhysicalDevice physical = VK_NULL_HANDLE;
    const char *extension = VK_EXT_SCALAR_BLOCK_LAYOUT_EXTENSION_NAME;
    bool enable_extension = false;
    for (uint32_t i = 0; i < count; i++) {
        VkPhysicalDeviceProperties props;
        vkGetPhysicalDeviceProperties(devices[i], &props);
        if (props.apiVersion < VK_API_VERSION_1_1 ||
            (physical && props.deviceType != VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU)) {
            continue;
        }
        bool needs_extension = MIN(api_version, props.apiVersion) < VK_API_VERSION_1_2;
        if (needs_extension && !has_scalar_extension(devices[i], vkEnumerateDeviceExtensionProperties)) {
            continue;
        }
        VkPhysicalDeviceScalarBlockLayoutFeatures scalar = {
            .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SCALAR_BLOCK_LAYOUT_FEATURES,
        };
        VkPhysicalDeviceFeatures2 features = {
            .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2,
            .pNext = &scalar,
        };
        vkGetPhysicalDeviceFeatures2(devices[i], &features);
        if (!scalar.scalarBlockLayout || !features.features.shaderInt64) {
            continue;
        }

        uint32_t families;
        vkGetPhysicalDeviceQueueFamilyProperties(devices[i], &families, NULL);
        if (!families) {
            continue;
        }
        g_autofree VkQueueFamilyProperties *queues = g_try_new(VkQueueFamilyProperties, families);
        if (!queues) {
            return false;
        }
        vkGetPhysicalDeviceQueueFamilyProperties(devices[i], &families, queues);
        for (uint32_t j = 0; j < families; j++) {
            if (queues[j].queueCount && (queues[j].queueFlags & VK_QUEUE_COMPUTE_BIT)) {
                physical = devices[i];
                *queue_family = j;
                enable_extension = needs_extension;
                break;
            }
        }
        if (physical == devices[i] && props.deviceType == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU) {
            break;
        }
    }
    if (!physical) {
        return false;
    }
    vkGetPhysicalDeviceMemoryProperties(physical, &metal->memory_props);

    VkPhysicalDeviceScalarBlockLayoutFeatures scalar = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SCALAR_BLOCK_LAYOUT_FEATURES,
        .scalarBlockLayout = VK_TRUE,
    };
    VkPhysicalDeviceFeatures enabled = { .shaderInt64 = VK_TRUE };
    float priority = 1.0f;
    VkDeviceQueueCreateInfo queue = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = *queue_family,
        .queueCount = 1,
        .pQueuePriorities = &priority,
    };
    VkDeviceCreateInfo device_info = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .pNext = &scalar,
        .queueCreateInfoCount = 1,
        .pQueueCreateInfos = &queue,
        .enabledExtensionCount = enable_extension,
        .ppEnabledExtensionNames = enable_extension ? &extension : NULL,
        .pEnabledFeatures = &enabled,
    };
    VkDevice device;
    if (vkCreateDevice(physical, &device_info, NULL, &device) != VK_SUCCESS) {
        return false;
    }
    metal->device = device;
#define LOAD_DEVICE(name) \
    metal->name = (PFN_##name)vkGetDeviceProcAddr(device, #name); \
    if (!metal->name) { return false; }
    VK_DEVICE_FUNCTIONS(LOAD_DEVICE)
#undef LOAD_DEVICE
    metal->vkGetDeviceQueue(device, *queue_family, 0, &metal->queue);
    return true;
}

GPUMetal *gpu_metal_create(void)
{
    GPUMetal *metal = calloc(1, sizeof(*metal));
    if (!metal) {
        return NULL;
    }
    uint32_t queue_family;
    if (!open_device(metal, &queue_family)) {
        gpu_metal_destroy(metal);
        return NULL;
    }
    VkDescriptorPoolSize sizes[] = {
        { VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 24 },
        { VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER, 8 },
    };
    VkDescriptorPoolCreateInfo pool = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO,
        .maxSets = 3,
        .poolSizeCount = 2,
        .pPoolSizes = sizes,
    };
    VkCommandPoolCreateInfo commands = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
        .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT,
        .queueFamilyIndex = queue_family,
    };
    VkFenceCreateInfo fence = { .sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO };
    const VkDescriptorType clear_types[] = {
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER,
    };
    const VkDescriptorType draw_types[] = {
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
    };
    const VkDescriptorType shade_types[] = {
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
        VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
    };
    if (metal->vkCreateDescriptorPool(metal->device, &pool, NULL, &metal->descriptors) != VK_SUCCESS ||
        metal->vkCreateCommandPool(metal->device, &commands, NULL, &metal->commands) != VK_SUCCESS ||
        metal->vkCreateFence(metal->device, &fence, NULL, &metal->fence) != VK_SUCCESS ||
        !make_layout(metal, 2, clear_types, &metal->clear_layout) ||
        !make_layout(metal, 7, draw_types, &metal->draw_layout) ||
        !make_layout(metal, 10, shade_types, &metal->shade_layout) ||
        !make_pipeline(metal, metal->clear_layout, &metal->clear_pipe_layout, &metal->clear_pipe,
                       gpu_vulkan_clear_spirv, gpu_vulkan_clear_spirv_words) ||
        !make_pipeline(metal, metal->draw_layout, &metal->draw_pipe_layout, &metal->draw_pipe,
                       gpu_vulkan_draw_spirv, gpu_vulkan_draw_spirv_words) ||
        !make_pipeline(metal, metal->shade_layout, &metal->shade_pipe_layout, &metal->shade_pipe,
                       gpu_vulkan_shade_spirv, gpu_vulkan_shade_spirv_words)) {
        gpu_metal_destroy(metal);
        return NULL;
    }
    VkDescriptorSetAllocateInfo alloc = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO,
        .descriptorPool = metal->descriptors,
        .descriptorSetCount = 1,
    };
    alloc.pSetLayouts = &metal->clear_layout;
    if (metal->vkAllocateDescriptorSets(metal->device, &alloc, &metal->clear_set) != VK_SUCCESS) {
        gpu_metal_destroy(metal);
        return NULL;
    }
    alloc.pSetLayouts = &metal->draw_layout;
    if (metal->vkAllocateDescriptorSets(metal->device, &alloc, &metal->draw_set) != VK_SUCCESS) {
        gpu_metal_destroy(metal);
        return NULL;
    }
    alloc.pSetLayouts = &metal->shade_layout;
    if (metal->vkAllocateDescriptorSets(metal->device, &alloc, &metal->shade_set) != VK_SUCCESS) {
        gpu_metal_destroy(metal);
        return NULL;
    }
    VkCommandBufferAllocateInfo command = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = metal->commands,
        .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY,
        .commandBufferCount = 1,
    };
    if (metal->vkAllocateCommandBuffers(metal->device, &command, &metal->command) != VK_SUCCESS) {
        gpu_metal_destroy(metal);
        return NULL;
    }
    return metal;
}

uint8_t *gpu_metal_clear_row(GPUMetal *metal, uint32_t color, size_t size)
{
    GPUVulkanBuffer *b = metal->buffers;
    if (metal->failed) {
        return NULL;
    }
    if (metal->clear_size >= size && metal->clear_color == color) {
        return b[CLEAR_ROW].cached ? b[CLEAR_ROW].map : metal->clear_host;
    }
    metal->clear_size = 0;
    uint32_t clear_uniform[2] = { color, (uint32_t)(size / 4) };
    if (!gpu_metal_buffer(metal, &b[CLEAR_ROW], size) ||
        !gpu_metal_buffer(metal, &b[DRAW_UNIFORM], sizeof(clear_uniform))) {
        return NULL;
    }
    memcpy(b[DRAW_UNIFORM].map, clear_uniform, sizeof(clear_uniform));
    write_buffer(metal, metal->clear_set, 0, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, CLEAR_ROW, size);
    write_buffer(metal, metal->clear_set, 1, VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER,
                 DRAW_UNIFORM, sizeof(clear_uniform));
    if (!submit(metal, metal->clear_pipe, metal->clear_pipe_layout, metal->clear_set,
                (uint32_t)((size / 4 + 63) / 64), 1)) {
        return NULL;
    }
    if (!b[CLEAR_ROW].cached) {
        uint8_t *host = realloc(metal->clear_host, size);
        if (!host) {
            return NULL;
        }
        metal->clear_host = host;
        memcpy(host, b[CLEAR_ROW].map, size);
    } else {
        free(metal->clear_host);
        metal->clear_host = NULL;
    }
    metal->clear_color = color;
    metal->clear_size = size;
    return b[CLEAR_ROW].cached ? b[CLEAR_ROW].map : metal->clear_host;
}

static void copy_rows(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                      unsigned width, unsigned height)
{
    for (unsigned y = 0; y < height; y++) {
        memcpy(dst + y * dst_stride, src + y * src_stride, width * 4);
    }
}

bool gpu_metal_draw(GPUMetal *metal, const GPUMetalDraw *draw,
                   uint8_t *image, size_t stride,
                   const uint8_t *texture, size_t texture_size,
                   const uint32_t *axes, size_t axes_size,
                   const void *tiles, const uint32_t *lookup, uint32_t *pixels)
{
    size_t row_size = draw->width * 4;
    size_t image_size = row_size * draw->height;
    size_t lookup_size = draw->mode == GPU_METAL_PREMULTIPLIED ? 1024 : 4096;
    GPUVulkanBuffer *b = metal->buffers;
    const unsigned buffers[] = { IMAGE, DRAW_UNIFORM, TEXTURE, AXES, TILES, LOOKUP, STATS };
    const size_t sizes[] = {
        image_size, sizeof(*draw), texture_size, axes_size,
        tiles ? 8192 : 0, lookup ? lookup_size : 0, 8,
    };
    for (unsigned i = 0; i < G_N_ELEMENTS(buffers); i++) {
        size_t size = MAX(sizes[i], 4);
        if (!gpu_metal_buffer(metal, &b[buffers[i]], size)) {
            return false;
        }
        VkDescriptorType type = i == 1 ? VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER :
                                         VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
        write_buffer(metal, metal->draw_set, i, type, buffers[i], size);
    }
    copy_rows(b[IMAGE].map, row_size, image, stride, draw->width, draw->height);
    memcpy(b[DRAW_UNIFORM].map, draw, sizeof(*draw));
    uint32_t *stats = b[STATS].map;
    stats[0] = stats[1] = 0;
    if (texture && texture_size) { memcpy(b[TEXTURE].map, texture, texture_size); }
    if (axes && axes_size) { memcpy(b[AXES].map, axes, axes_size); }
    if (tiles) { memcpy(b[TILES].map, tiles, 8192); }
    if (lookup) { memcpy(b[LOOKUP].map, lookup, lookup_size); }
    if (!submit(metal, metal->draw_pipe, metal->draw_pipe_layout, metal->draw_set,
                (draw->width + 31) / 32, (draw->height + 3) / 4) || stats[1]) {
        return false;
    }
    copy_rows(image, stride, b[IMAGE].map, row_size, draw->width, draw->height);
    *pixels = stats[0];
    return true;
}

bool gpu_metal_shade(GPUMetal *metal, const GPUMetalDraw *draw,
                    const GPUMetalFragment *fragment, const GPUMetalFragmentOp *ops,
                    const uint32_t *constants, unsigned constant_count,
                    const uint8_t *texture[2], const uint32_t *varyings, size_t varying_count,
                    const GPUMetalTriangle *triangles, const void *tiles,
                    uint8_t *image, size_t stride, uint32_t *pixels)
{
    size_t row_size = draw->width * 4;
    size_t image_size = row_size * draw->height;
    size_t texture_size[2];
    for (unsigned i = 0; i < 2; i++) {
        texture_size[i] = (size_t)fragment->texture[i].width * fragment->texture[i].height * 4;
    }
    size_t packed = texture_size[0] + texture_size[1];
    size_t ops_size = fragment->op_count * sizeof(*ops);
    size_t constants_size = constant_count * sizeof(*constants);
    size_t triangles_size = draw->count * sizeof(*triangles);
    size_t varying_size = varying_count * sizeof(*varyings);
    GPUVulkanBuffer *b = metal->buffers;
    const unsigned buffers[] = {
        IMAGE, DRAW_UNIFORM, TEXTURE, VARYINGS, TILES, FRAGMENT_UNIFORM,
        STATS, OPS, CONSTANTS, TRIANGLES,
    };
    const size_t sizes[] = {
        image_size, sizeof(*draw), packed, varying_size, tiles ? 8192 : 0,
        sizeof(*fragment), 8, ops_size, constants_size, triangles_size,
    };
    for (unsigned i = 0; i < G_N_ELEMENTS(buffers); i++) {
        size_t size = MAX(sizes[i], 4);
        if (!gpu_metal_buffer(metal, &b[buffers[i]], size)) {
            return false;
        }
        VkDescriptorType type = i == 1 || i == 5 ? VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER :
                                                   VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
        write_buffer(metal, metal->shade_set, i, type, buffers[i], size);
    }
    copy_rows(b[IMAGE].map, row_size, image, stride, draw->width, draw->height);
    memcpy(b[DRAW_UNIFORM].map, draw, sizeof(*draw));
    memcpy(b[FRAGMENT_UNIFORM].map, fragment, sizeof(*fragment));
    uint32_t *stats = b[STATS].map;
    stats[0] = stats[1] = 0;
    if (texture_size[0] && texture[0]) { memcpy(b[TEXTURE].map, texture[0], texture_size[0]); }
    if (texture_size[1] && texture[1]) {
        memcpy((uint8_t *)b[TEXTURE].map + texture_size[0], texture[1], texture_size[1]);
    }
    if (varying_size) { memcpy(b[VARYINGS].map, varyings, varying_size); }
    if (tiles) { memcpy(b[TILES].map, tiles, 8192); }
    if (ops_size) { memcpy(b[OPS].map, ops, ops_size); }
    if (constants_size) { memcpy(b[CONSTANTS].map, constants, constants_size); }
    if (triangles_size) { memcpy(b[TRIANGLES].map, triangles, triangles_size); }
    if (!submit(metal, metal->shade_pipe, metal->shade_pipe_layout, metal->shade_set,
                (draw->width + 31) / 32, (draw->height + 3) / 4) || stats[1]) {
        return false;
    }
    copy_rows(image, stride, b[IMAGE].map, row_size, draw->width, draw->height);
    *pixels = stats[0];
    return true;
}

GPUMetalProgram *gpu_metal_get_program(GPUMetal *metal, const void *clauses, size_t size,
                                      uint32_t preload, uint32_t state,
                                      GPUMetalLowerProgram lower, const void *opaque)
{
    (void)metal; (void)clauses; (void)size; (void)preload; (void)state; (void)lower; (void)opaque;
    return NULL;
}

const GPUMetalProgramCode *gpu_metal_program_code(const GPUMetalProgram *program)
{
    (void)program;
    return NULL;
}

bool gpu_metal_render(GPUMetal *metal, const GPUMetalRender *draw,
                     const GPUMetalVertex *vertices, unsigned count,
                     const uint32_t *spans, size_t span_count,
                     const uint32_t *axes, size_t axis_count,
                     const uint8_t *texture, uint8_t *image, size_t stride,
                     GPUMetalProgram *program, const uint32_t *constants,
                     uint32_t expected_pixels)
{
    (void)metal; (void)draw; (void)vertices; (void)count; (void)spans; (void)span_count;
    (void)axes; (void)axis_count; (void)texture; (void)image; (void)stride;
    (void)program; (void)constants; (void)expected_pixels;
    return false;
}
