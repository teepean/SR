// rbbench.c (sr64-9f, 2026-12-05): how long does a small "readback" copy on a SECOND queue take while the main
// queue is busy?
//
// The emulator reads GPU-written memory back with a tiny vkCmdCopyBuffer on queue 0 of a transfer-only family
// ("readback queue"), so the copy does not sit behind the main queue's backlog. Counters in the game say such a copy
// takes ~0.07 ms from vkQueueSubmit to its fence when the GPU has little to do and 0.5-0.8 ms when it is busy, although
// the data was finished. This measures that latency alone:
//   load thread: keeps the main (graphics+compute) queue busy with batches of compute dispatches of a chosen length,
//                a few batches in flight, each batch signalling a timeline semaphore (like the emulator's ticks)
//   probe:       every ~1.5 ms a copy of `bytes` from a device-local buffer to a host-visible one on the probe queue;
//                latency = vkQueueSubmit -> fence (spin on vkGetFenceStatus), as the emulator does
// Variants: probe queue = transfer-only family / a second queue of the graphics family; the probe's submit waits on
// nothing / on an already reached timeline value (what the emulator does for finished data).
// Also printed: main queue throughput (dispatches per second) with and without the probes.
//
// build: glslc burn.comp -o burn.spv && xxd -i burn.spv > burn_spv.h && gcc -O2 -pthread -o rbbench rbbench.c -lvulkan
// run:   ./rbbench            (about 40 s on the GPU; standalone, touches no game or emulator file)
#define _GNU_SOURCE
#include <vulkan/vulkan.h>

#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "burn_spv.h"

#define CHECK(call)                                                                                  \
	do {                                                                                             \
		VkResult r_ = (call);                                                                        \
		if (r_ != VK_SUCCESS) {                                                                      \
			fprintf(stderr, "%s failed: %d (line %d)\n", #call, (int)r_, __LINE__);                   \
			exit(1);                                                                                 \
		}                                                                                            \
	} while (0)

enum { PROBES = 400, IN_FLIGHT = 3 };

static VkDevice         device;
static VkQueue          main_queue;
static VkPipelineLayout layout;
static VkPipeline       pipeline;
static VkDescriptorSet  set;
static VkSemaphore      timeline;

struct Push {
	uint32_t iters, base, salt;
};

struct Load {
	const char*     name;
	uint32_t        dispatches;   // per batch
	uint32_t        iters;        // loop steps of each dispatch
	uint32_t        groups;       // workgroups of each dispatch
	VkCommandBuffer cmd;
};

static atomic_int       stop_load;
static atomic_ullong    batches_done;
static _Atomic uint64_t next_value;
static const struct Load* current_load;

static double NowUs(void) {
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return (double)t.tv_sec * 1e6 + (double)t.tv_nsec / 1e3;
}

static int CompareDouble(const void* a, const void* b) {
	const double x = *(const double*)a, y = *(const double*)b;
	return x < y ? -1 : x > y ? 1 : 0;
}

static void* LoadThread(void* arg) {
	(void)arg;
	const struct Load* load = current_load;
	while (!atomic_load(&stop_load)) {
		const uint64_t value = atomic_fetch_add(&next_value, 1) + 1;
		const VkTimelineSemaphoreSubmitInfo timeline_info = {.sType                     = VK_STRUCTURE_TYPE_TIMELINE_SEMAPHORE_SUBMIT_INFO,
		                                                     .signalSemaphoreValueCount = 1,
		                                                     .pSignalSemaphoreValues    = &value};
		const VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .pNext = &timeline_info, .commandBufferCount = 1,
		                             .pCommandBuffers = &load->cmd, .signalSemaphoreCount = 1, .pSignalSemaphores = &timeline};
		CHECK(vkQueueSubmit(main_queue, 1, &submit, VK_NULL_HANDLE));
		if (value > IN_FLIGHT) {   // keep IN_FLIGHT batches queued
			const uint64_t              wait_value = value - IN_FLIGHT;
			const VkSemaphoreWaitInfo wait       = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_WAIT_INFO, .semaphoreCount = 1,
			                                        .pSemaphores = &timeline, .pValues = &wait_value};
			CHECK(vkWaitSemaphores(device, &wait, UINT64_MAX));
			atomic_store(&batches_done, wait_value);
		}
	}
	const uint64_t              last = atomic_load(&next_value);
	const VkSemaphoreWaitInfo wait = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_WAIT_INFO, .semaphoreCount = 1, .pSemaphores = &timeline,
	                                  .pValues = &last};
	CHECK(vkWaitSemaphores(device, &wait, UINT64_MAX));
	return NULL;
}

static uint32_t FindMemory(VkPhysicalDevice physical, uint32_t bits, VkMemoryPropertyFlags wanted) {
	VkPhysicalDeviceMemoryProperties properties;
	vkGetPhysicalDeviceMemoryProperties(physical, &properties);
	for (uint32_t i = 0; i < properties.memoryTypeCount; i++) {
		if ((bits & (1u << i)) != 0 && (properties.memoryTypes[i].propertyFlags & wanted) == wanted) return i;
	}
	fprintf(stderr, "no memory type\n");
	exit(1);
}

static VkBuffer MakeBuffer(VkPhysicalDevice physical, VkDeviceSize size, VkBufferUsageFlags usage, VkMemoryPropertyFlags wanted) {
	const VkBufferCreateInfo info = {.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = size, .usage = usage};
	VkBuffer                 buffer;
	CHECK(vkCreateBuffer(device, &info, NULL, &buffer));
	VkMemoryRequirements requirements;
	vkGetBufferMemoryRequirements(device, buffer, &requirements);
	const VkMemoryAllocateInfo allocate = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = requirements.size,
	                                       .memoryTypeIndex = FindMemory(physical, requirements.memoryTypeBits, wanted)};
	VkDeviceMemory             memory;
	CHECK(vkAllocateMemory(device, &allocate, NULL, &memory));
	CHECK(vkBindBufferMemory(device, buffer, memory, 0));
	return buffer;
}

struct Probe {
	const char*     name;
	VkQueue         queue;
	VkCommandBuffer cmd;
	VkFence         fence;
};

// PROBES copies of `bytes` on the probe queue, one every ~1.5 ms; wait_mode 0 = no semaphore, 1 = wait on a timeline
// value that is already reached. Prints median / mean / p90 / max of submit -> fence in us.
static void RunProbes(const struct Probe* probe, VkBuffer source, VkBuffer target, VkDeviceSize bytes, int wait_mode,
                      double* median, double* mean, double* p90, double* max) {
	static double latency[PROBES];
	for (int i = 0; i < PROBES; i++) {
		struct timespec pause = {.tv_sec = 0, .tv_nsec = 1200000 + (i % 7) * 100000};
		nanosleep(&pause, NULL);
		const VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
		                                        .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT};
		CHECK(vkResetCommandBuffer(probe->cmd, 0));
		CHECK(vkBeginCommandBuffer(probe->cmd, &begin));
		const VkBufferCopy region = {.srcOffset = 0, .dstOffset = 0, .size = bytes};
		vkCmdCopyBuffer(probe->cmd, source, target, 1, &region);
		CHECK(vkEndCommandBuffer(probe->cmd));
		uint64_t reached = 0;
		CHECK(vkGetSemaphoreCounterValue(device, timeline, &reached));
		const VkPipelineStageFlags          stage         = VK_PIPELINE_STAGE_TRANSFER_BIT;
		const VkTimelineSemaphoreSubmitInfo timeline_info = {.sType                   = VK_STRUCTURE_TYPE_TIMELINE_SEMAPHORE_SUBMIT_INFO,
		                                                     .waitSemaphoreValueCount = 1,
		                                                     .pWaitSemaphoreValues    = &reached};
		VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &probe->cmd};
		if (wait_mode == 1 && reached != 0) {
			submit.pNext              = &timeline_info;
			submit.waitSemaphoreCount = 1;
			submit.pWaitSemaphores    = &timeline;
			submit.pWaitDstStageMask  = &stage;
		}
		const double start = NowUs();
		CHECK(vkQueueSubmit(probe->queue, 1, &submit, probe->fence));
		for (;;) {
			const VkResult status = vkGetFenceStatus(device, probe->fence);
			if (status == VK_SUCCESS) break;
			if (status != VK_NOT_READY) {
				fprintf(stderr, "fence status %d\n", (int)status);
				exit(1);
			}
			__builtin_ia32_pause();
		}
		latency[i] = NowUs() - start;
		CHECK(vkResetFences(device, 1, &probe->fence));
	}
	double sum = 0;
	for (int i = 0; i < PROBES; i++) sum += latency[i];
	qsort(latency, PROBES, sizeof(double), CompareDouble);
	*median = latency[PROBES / 2];
	*mean   = sum / PROBES;
	*p90    = latency[PROBES * 9 / 10];
	*max    = latency[PROBES - 1];
}

int main(void) {
	const VkApplicationInfo    app           = {.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .pApplicationName = "rbbench",
	                                            .apiVersion = VK_API_VERSION_1_2};
	const VkInstanceCreateInfo instance_info = {.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app};
	VkInstance                 instance;
	CHECK(vkCreateInstance(&instance_info, NULL, &instance));
	uint32_t         count = 16;
	VkPhysicalDevice devices[16];
	(void)vkEnumeratePhysicalDevices(instance, &count, devices);
	VkPhysicalDevice           physical = VK_NULL_HANDLE;
	VkPhysicalDeviceProperties properties;
	for (uint32_t i = 0; i < count; i++) {
		vkGetPhysicalDeviceProperties(devices[i], &properties);
		if (properties.deviceType == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU) {
			physical = devices[i];
			break;
		}
	}
	if (physical == VK_NULL_HANDLE) {
		fprintf(stderr, "no discrete GPU\n");
		return 1;
	}
	uint32_t                family_count = 16;
	VkQueueFamilyProperties families[16];
	vkGetPhysicalDeviceQueueFamilyProperties(physical, &family_count, families);
	uint32_t main_family = UINT32_MAX, transfer_family = UINT32_MAX;
	for (uint32_t i = 0; i < family_count; i++) {
		const VkQueueFlags flags = families[i].queueFlags;
		if (main_family == UINT32_MAX && (flags & VK_QUEUE_COMPUTE_BIT) != 0 && (flags & VK_QUEUE_GRAPHICS_BIT) != 0) main_family = i;
		if (transfer_family == UINT32_MAX && (flags & VK_QUEUE_TRANSFER_BIT) != 0 &&
		    (flags & (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT)) == 0 && families[i].queueCount != 0) {
			transfer_family = i;
		}
	}
	if (main_family == UINT32_MAX) {
		fprintf(stderr, "no graphics+compute family\n");
		return 1;
	}
	const uint32_t main_queues = families[main_family].queueCount >= 2 ? 2 : 1;
	printf("device: %s; main family %u (%u queues, flags 0x%x)", properties.deviceName, main_family, families[main_family].queueCount,
	       families[main_family].queueFlags);
	if (transfer_family != UINT32_MAX) {
		printf("; transfer-only family %u (%u queues, flags 0x%x)", transfer_family, families[transfer_family].queueCount,
		       families[transfer_family].queueFlags);
	}
	printf("\n");

	const float             priorities[2]   = {1.0f, 1.0f};
	VkDeviceQueueCreateInfo queue_infos[2]  = {{.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO, .queueFamilyIndex = main_family,
	                                            .queueCount = main_queues, .pQueuePriorities = priorities},
	                                           {.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO, .queueFamilyIndex = transfer_family,
	                                            .queueCount = 1, .pQueuePriorities = priorities}};
	VkPhysicalDeviceVulkan12Features features12 = {.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES,
	                                               .timelineSemaphore = VK_TRUE};
	const VkDeviceCreateInfo device_info = {.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO, .pNext = &features12,
	                                        .queueCreateInfoCount = transfer_family != UINT32_MAX ? 2u : 1u,
	                                        .pQueueCreateInfos    = queue_infos};
	CHECK(vkCreateDevice(physical, &device_info, NULL, &device));
	vkGetDeviceQueue(device, main_family, 0, &main_queue);

	const VkSemaphoreTypeCreateInfo type_info = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_TYPE_CREATE_INFO,
	                                             .semaphoreType = VK_SEMAPHORE_TYPE_TIMELINE, .initialValue = 0};
	const VkSemaphoreCreateInfo     sem_info  = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO, .pNext = &type_info};
	CHECK(vkCreateSemaphore(device, &sem_info, NULL, &timeline));

	VkBuffer out    = MakeBuffer(physical, 64u * 4u * 8192u, VK_BUFFER_USAGE_STORAGE_BUFFER_BIT, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
	VkBuffer source = MakeBuffer(physical, 1u << 20, VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT,
	                             VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
	VkBuffer target = MakeBuffer(physical, 1u << 20, VK_BUFFER_USAGE_TRANSFER_DST_BIT,
	                             VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT);

	const VkDescriptorSetLayoutBinding    binding  = {.binding = 0, .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .descriptorCount = 1,
	                                                  .stageFlags = VK_SHADER_STAGE_COMPUTE_BIT};
	const VkDescriptorSetLayoutCreateInfo set_info = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO, .bindingCount = 1,
	                                                  .pBindings = &binding};
	VkDescriptorSetLayout                 set_layout;
	CHECK(vkCreateDescriptorSetLayout(device, &set_info, NULL, &set_layout));
	const VkPushConstantRange        range       = {.stageFlags = VK_SHADER_STAGE_COMPUTE_BIT, .offset = 0, .size = sizeof(struct Push)};
	const VkPipelineLayoutCreateInfo layout_info = {.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO, .setLayoutCount = 1,
	                                                .pSetLayouts = &set_layout, .pushConstantRangeCount = 1, .pPushConstantRanges = &range};
	CHECK(vkCreatePipelineLayout(device, &layout_info, NULL, &layout));
	const VkDescriptorPoolSize       pool_size  = {.type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .descriptorCount = 1};
	const VkDescriptorPoolCreateInfo dpool_info = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO, .maxSets = 1, .poolSizeCount = 1,
	                                               .pPoolSizes = &pool_size};
	VkDescriptorPool                 dpool;
	CHECK(vkCreateDescriptorPool(device, &dpool_info, NULL, &dpool));
	const VkDescriptorSetAllocateInfo set_allocate = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO, .descriptorPool = dpool,
	                                                  .descriptorSetCount = 1, .pSetLayouts = &set_layout};
	CHECK(vkAllocateDescriptorSets(device, &set_allocate, &set));
	const VkDescriptorBufferInfo buffer_binding = {.buffer = out, .offset = 0, .range = VK_WHOLE_SIZE};
	const VkWriteDescriptorSet   write          = {.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = set, .dstBinding = 0,
	                                               .descriptorCount = 1, .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
	                                               .pBufferInfo = &buffer_binding};
	vkUpdateDescriptorSets(device, 1, &write, 0, NULL);
	const VkShaderModuleCreateInfo module_info = {.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO, .codeSize = burn_spv_len,
	                                              .pCode = (const uint32_t*)burn_spv};
	VkShaderModule                 module;
	CHECK(vkCreateShaderModule(device, &module_info, NULL, &module));
	const VkComputePipelineCreateInfo pipeline_info = {
	    .sType  = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
	    .stage  = {.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, .stage = VK_SHADER_STAGE_COMPUTE_BIT, .module = module,
	               .pName = "main"},
	    .layout = layout};
	CHECK(vkCreateComputePipelines(device, VK_NULL_HANDLE, 1, &pipeline_info, NULL, &pipeline));

	// the loads: batches of dispatches (one group of 64 threads runs `iters` dependent loop steps: 20,000 = ~0.37 ms)
	struct Load loads[] = {
	    {"idle main queue", 0, 0, 0, VK_NULL_HANDLE},
	    {"batches of 64 short dispatches (~0.04 ms each)", 64, 2000, 1, VK_NULL_HANDLE},
	    {"batches of 8 dispatches of ~0.4 ms", 8, 20000, 1, VK_NULL_HANDLE},
	    {"batches of 2 dispatches of ~2 ms", 2, 100000, 1, VK_NULL_HANDLE},
	    {"batches of 1 dispatch of ~8 ms", 1, 400000, 1, VK_NULL_HANDLE},
	    {"batches of 1 wide dispatch (4096 groups, ~0.4 ms steps)", 1, 20000, 4096, VK_NULL_HANDLE},
	};
	const size_t                  load_count = sizeof(loads) / sizeof(loads[0]);
	const VkCommandPoolCreateInfo main_pool_info = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO, .queueFamilyIndex = main_family};
	VkCommandPool                 main_pool;
	CHECK(vkCreateCommandPool(device, &main_pool_info, NULL, &main_pool));
	for (size_t l = 1; l < load_count; l++) {
		const VkCommandBufferAllocateInfo info = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = main_pool,
		                                          .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1};
		CHECK(vkAllocateCommandBuffers(device, &info, &loads[l].cmd));
		const VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
		                                        .flags = VK_COMMAND_BUFFER_USAGE_SIMULTANEOUS_USE_BIT};
		CHECK(vkBeginCommandBuffer(loads[l].cmd, &begin));
		vkCmdBindPipeline(loads[l].cmd, VK_PIPELINE_BIND_POINT_COMPUTE, pipeline);
		vkCmdBindDescriptorSets(loads[l].cmd, VK_PIPELINE_BIND_POINT_COMPUTE, layout, 0, 1, &set, 0, NULL);
		for (uint32_t d = 0; d < loads[l].dispatches; d++) {
			const struct Push push = {loads[l].iters, 0, d};
			vkCmdPushConstants(loads[l].cmd, layout, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(push), &push);
			vkCmdDispatch(loads[l].cmd, loads[l].groups, 1, 1);
		}
		CHECK(vkEndCommandBuffer(loads[l].cmd));
	}

	// the probes
	struct Probe probes[2];
	size_t       probe_count = 0;
	uint32_t     probe_families[2];
	uint32_t     probe_indices[2];
	if (transfer_family != UINT32_MAX) {
		probes[probe_count].name       = "transfer-only family";
		probe_families[probe_count]    = transfer_family;
		probe_indices[probe_count++]   = 0;
	}
	if (main_queues == 2) {
		probes[probe_count].name     = "second queue of the main family";
		probe_families[probe_count]  = main_family;
		probe_indices[probe_count++] = 1;
	}
	for (size_t p = 0; p < probe_count; p++) {
		vkGetDeviceQueue(device, probe_families[p], probe_indices[p], &probes[p].queue);
		const VkCommandPoolCreateInfo pool_info = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
		                                           .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT,
		                                           .queueFamilyIndex = probe_families[p]};
		VkCommandPool                 pool;
		CHECK(vkCreateCommandPool(device, &pool_info, NULL, &pool));
		const VkCommandBufferAllocateInfo info = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = pool,
		                                          .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1};
		CHECK(vkAllocateCommandBuffers(device, &info, &probes[p].cmd));
		const VkFenceCreateInfo fence_info = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
		CHECK(vkCreateFence(device, &fence_info, NULL, &probes[p].fence));
	}

	static const VkDeviceSize sizes[] = {4096, 131072};
	for (size_t l = 0; l < load_count; l++) {
		printf("\nmain queue: %s\n", loads[l].name);
		pthread_t thread;
		double    alone = 0;
		if (l != 0) {
			current_load = &loads[l];
			atomic_store(&stop_load, 0);
			pthread_create(&thread, NULL, LoadThread, NULL);
			struct timespec settle = {.tv_sec = 0, .tv_nsec = 200000000};
			nanosleep(&settle, NULL);
			const unsigned long long before = atomic_load(&batches_done);
			const double             t0     = NowUs();
			struct timespec          second = {.tv_sec = 1, .tv_nsec = 0};
			nanosleep(&second, NULL);
			alone = (double)(atomic_load(&batches_done) - before) * loads[l].dispatches / ((NowUs() - t0) / 1e6);
			printf("  main queue alone: %.0f dispatches per second (%.3f ms per batch)\n", alone,
			       alone > 0 ? 1e3 * loads[l].dispatches / alone : 0.0);
		}
		for (size_t p = 0; p < probe_count; p++) {
			for (int wait_mode = 0; wait_mode < 2; wait_mode++) {
				for (size_t s = 0; s < sizeof(sizes) / sizeof(sizes[0]); s++) {
					double                   median, mean, p90, max;
					const unsigned long long before = atomic_load(&batches_done);
					const double             t0     = NowUs();
					RunProbes(&probes[p], source, target, sizes[s], wait_mode, &median, &mean, &p90, &max);
					const double with = l != 0 ? (double)(atomic_load(&batches_done) - before) * loads[l].dispatches / ((NowUs() - t0) / 1e6)
					                           : 0.0;
					printf("  probe on %-32s %-28s %6llu B: median %7.1f us, mean %7.1f, p90 %7.1f, max %8.1f", probes[p].name,
					       wait_mode == 0 ? "no semaphore wait" : "waits a reached timeline value", (unsigned long long)sizes[s], median,
					       mean, p90, max);
					if (l != 0) printf("; main queue %.0f dispatches/s (%+.1f %%)", with, alone > 0 ? 100.0 * (with - alone) / alone : 0.0);
					printf("\n");
					fflush(stdout);
				}
			}
		}
		if (l != 0) {
			atomic_store(&stop_load, 1);
			pthread_join(thread, NULL);
		}
	}
	return 0;
}
