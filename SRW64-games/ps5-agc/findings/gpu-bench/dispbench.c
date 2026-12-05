// dispbench.c (sr64-9f, 2026-12-05): how does this GPU run many small compute dispatches?
//
// One workgroup of 64 threads runs a dependent loop (burn.comp): a "lone warp" latency chain like a small emulated
// wave64 program. The tests put N such dispatches into one command buffer in different ways and time the whole buffer
// with GPU timestamps and with the CPU clock (submit -> fence):
//   seq      N dispatches of 1 group, same pipeline, no barrier between them
//   barrier  the same with a compute->compute memory barrier between dispatches
//   groups   ONE dispatch of N groups (the same work as one dispatch)
//   pipes    N dispatches of 1 group cycling through 8 different pipelines, no barrier
//   submits  N dispatches, each in its own command buffer and vkQueueSubmit
//   copy     N dispatches with a 64-byte vkCmdCopyBuffer between them (an upload-like copy, no barrier)
//   copy+bar the same with a transfer->compute barrier after each copy
//   fill     N dispatches with a 64-byte vkCmdFillBuffer between them
// If "seq" grows like N * t(1), the GPU runs back-to-back dispatches one after another; if it stays near t(1), it
// overlaps them. "groups" is the fully parallel reference.
//
// build: glslc burn.comp -o burn.spv && xxd -i burn.spv > burn_spv.h && gcc -O2 -o dispbench dispbench.c -lvulkan
// run:   ./dispbench [iterations of the loop, default 20000]
// Standalone: touches no game or emulator file. Runs about 10 s on the GPU.
#define _GNU_SOURCE
#include <vulkan/vulkan.h>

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

enum { MAX_N = 512, PIPES = 8, REPEAT = 15 };

static VkDevice         device;
static VkQueue          queue;
static VkCommandPool    pool;
static VkPipelineLayout layout;
static VkPipeline       pipelines[PIPES];
static VkDescriptorSet  set;
static VkQueryPool      queries;
static VkBuffer         buffer;
static VkBuffer         side;   // source / target of the small copies and fills
static double           period_ns;

static double NowMs(void) {
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return (double)t.tv_sec * 1e3 + (double)t.tv_nsec / 1e6;
}

static int CompareDouble(const void* a, const void* b) {
	const double x = *(const double*)a, y = *(const double*)b;
	return x < y ? -1 : x > y ? 1 : 0;
}

struct Push {
	uint32_t iters, base, salt;
};

enum Mode { Seq, Barrier, Groups, Pipes, Submits, Copy, CopyBarrier, Fill, MODES };

static void Dispatch(VkCommandBuffer cmd, uint32_t pipeline, uint32_t iters, uint32_t slot, uint32_t groups) {
	const struct Push push = {iters, slot * 64u, slot};
	vkCmdBindPipeline(cmd, VK_PIPELINE_BIND_POINT_COMPUTE, pipelines[pipeline]);
	vkCmdBindDescriptorSets(cmd, VK_PIPELINE_BIND_POINT_COMPUTE, layout, 0, 1, &set, 0, NULL);
	vkCmdPushConstants(cmd, layout, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(push), &push);
	vkCmdDispatch(cmd, groups, 1, 1);
}

// returns the GPU time of the whole work in ms (median of REPEAT), *cpu_ms = submit -> fence on the CPU clock
static double Run(enum Mode mode, uint32_t n, uint32_t iters, double* cpu_ms) {
	static VkCommandBuffer cmds[MAX_N + 2];
	static int             allocated = 0;
	if (!allocated) {
		const VkCommandBufferAllocateInfo info = {.sType              = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
		                                          .commandPool        = pool,
		                                          .level              = VK_COMMAND_BUFFER_LEVEL_PRIMARY,
		                                          .commandBufferCount = MAX_N + 2};
		CHECK(vkAllocateCommandBuffers(device, &info, cmds));
		allocated = 1;
	}
	VkFence                 fence;
	const VkFenceCreateInfo fence_info = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
	CHECK(vkCreateFence(device, &fence_info, NULL, &fence));
	double gpu[REPEAT], cpu[REPEAT];
	for (int repeat = 0; repeat < REPEAT; repeat++) {
		const uint32_t                 buffers = mode == Submits ? n + 2 : 1;
		const VkCommandBufferBeginInfo begin   = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
		                                          .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT};
		vkResetQueryPool(device, queries, 0, 2);
		if (mode != Submits) {
			VkCommandBuffer cmd = cmds[0];
			CHECK(vkResetCommandBuffer(cmd, 0));
			CHECK(vkBeginCommandBuffer(cmd, &begin));
			vkCmdWriteTimestamp(cmd, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, queries, 0);
			if (mode == Groups) {
				Dispatch(cmd, 0, iters, 0, n);
			} else {
				for (uint32_t i = 0; i < n; i++) {
					if (mode == Barrier && i != 0) {
						const VkMemoryBarrier barrier = {.sType         = VK_STRUCTURE_TYPE_MEMORY_BARRIER,
						                                 .srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
						                                 .dstAccessMask = VK_ACCESS_SHADER_READ_BIT | VK_ACCESS_SHADER_WRITE_BIT};
						vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1,
						                     &barrier, 0, NULL, 0, NULL);
					}
					if ((mode == Copy || mode == CopyBarrier) && i != 0) {
						// a 64-byte upload-like copy between two dispatches (side buffer -> side buffer, other range)
						const VkBufferCopy region = {.srcOffset = 0, .dstOffset = 4096 + 64 * (VkDeviceSize)i, .size = 64};
						vkCmdCopyBuffer(cmd, side, side, 1, &region);
						if (mode == CopyBarrier) {
							const VkMemoryBarrier barrier = {.sType         = VK_STRUCTURE_TYPE_MEMORY_BARRIER,
							                                 .srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT,
							                                 .dstAccessMask = VK_ACCESS_SHADER_READ_BIT};
							vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1,
							                     &barrier, 0, NULL, 0, NULL);
						}
					}
					if (mode == Fill && i != 0) vkCmdFillBuffer(cmd, side, 4096 + 64 * (VkDeviceSize)i, 64, i);
					Dispatch(cmd, mode == Pipes ? i % PIPES : 0, iters, i, 1);
				}
			}
			vkCmdWriteTimestamp(cmd, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, queries, 1);
			CHECK(vkEndCommandBuffer(cmd));
		} else {
			for (uint32_t i = 0; i < buffers; i++) {
				VkCommandBuffer cmd = cmds[i];
				CHECK(vkResetCommandBuffer(cmd, 0));
				CHECK(vkBeginCommandBuffer(cmd, &begin));
				if (i == 0) {
					vkCmdWriteTimestamp(cmd, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, queries, 0);
				} else if (i == buffers - 1) {
					vkCmdWriteTimestamp(cmd, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, queries, 1);
				} else {
					Dispatch(cmd, 0, iters, i - 1, 1);
				}
				CHECK(vkEndCommandBuffer(cmd));
			}
		}
		const double start = NowMs();
		for (uint32_t i = 0; i < buffers; i++) {
			const VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &cmds[i]};
			CHECK(vkQueueSubmit(queue, 1, &submit, i == buffers - 1 ? fence : VK_NULL_HANDLE));
		}
		CHECK(vkWaitForFences(device, 1, &fence, VK_TRUE, UINT64_MAX));
		cpu[repeat] = NowMs() - start;
		CHECK(vkResetFences(device, 1, &fence));
		uint64_t stamps[2] = {0, 0};
		CHECK(vkGetQueryPoolResults(device, queries, 0, 2, sizeof(stamps), stamps, sizeof(uint64_t),
		                            VK_QUERY_RESULT_64_BIT | VK_QUERY_RESULT_WAIT_BIT));
		gpu[repeat] = (double)(stamps[1] - stamps[0]) * period_ns / 1e6;
	}
	vkDestroyFence(device, fence, NULL);
	qsort(gpu, REPEAT, sizeof(double), CompareDouble);
	qsort(cpu, REPEAT, sizeof(double), CompareDouble);
	*cpu_ms = cpu[REPEAT / 2];
	return gpu[REPEAT / 2];
}

int main(int argc, char** argv) {
	uint32_t iters = argc > 1 ? (uint32_t)strtoul(argv[1], NULL, 0) : 20000u;

	const VkApplicationInfo    app           = {.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .pApplicationName = "dispbench",
	                                            .apiVersion = VK_API_VERSION_1_2};
	const VkInstanceCreateInfo instance_info = {.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app};
	VkInstance                 instance;
	CHECK(vkCreateInstance(&instance_info, NULL, &instance));
	uint32_t         count = 16;
	VkPhysicalDevice devices[16];
	CHECK(vkEnumeratePhysicalDevices(instance, &count, devices) == VK_INCOMPLETE ? VK_SUCCESS : VK_SUCCESS);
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
	vkGetPhysicalDeviceProperties(physical, &properties);
	period_ns = properties.limits.timestampPeriod;
	uint32_t                family_count = 16;
	VkQueueFamilyProperties families[16];
	vkGetPhysicalDeviceQueueFamilyProperties(physical, &family_count, families);
	uint32_t family = UINT32_MAX;
	for (uint32_t i = 0; i < family_count; i++) {
		if ((families[i].queueFlags & VK_QUEUE_COMPUTE_BIT) != 0 && (families[i].queueFlags & VK_QUEUE_GRAPHICS_BIT) != 0 &&
		    families[i].timestampValidBits != 0) {
			family = i;
			break;
		}
	}
	if (family == UINT32_MAX) {
		fprintf(stderr, "no graphics+compute queue family with timestamps\n");
		return 1;
	}
	printf("device: %s, queue family %u, timestamp period %.3f ns, loop iterations %u\n", properties.deviceName, family, period_ns,
	       iters);

	const float                   priority    = 1.0f;
	const VkDeviceQueueCreateInfo queue_info  = {.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO, .queueFamilyIndex = family,
	                                             .queueCount = 1, .pQueuePriorities = &priority};
	VkPhysicalDeviceVulkan12Features features12 = {.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES, .hostQueryReset = VK_TRUE};
	const VkDeviceCreateInfo      device_info = {.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO, .pNext = &features12,
	                                             .queueCreateInfoCount = 1, .pQueueCreateInfos = &queue_info};
	CHECK(vkCreateDevice(physical, &device_info, NULL, &device));
	vkGetDeviceQueue(device, family, 0, &queue);

	const VkCommandPoolCreateInfo pool_info = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
	                                           .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT, .queueFamilyIndex = family};
	CHECK(vkCreateCommandPool(device, &pool_info, NULL, &pool));
	const VkQueryPoolCreateInfo query_info = {.sType = VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO, .queryType = VK_QUERY_TYPE_TIMESTAMP,
	                                          .queryCount = 2};
	CHECK(vkCreateQueryPool(device, &query_info, NULL, &queries));

	// output buffer: MAX_N groups of 64 words
	const VkDeviceSize       bytes       = (VkDeviceSize)MAX_N * 64u * 4u;
	const VkBufferCreateInfo buffer_info = {.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = bytes,
	                                        .usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT};
	CHECK(vkCreateBuffer(device, &buffer_info, NULL, &buffer));
	VkMemoryRequirements requirements;
	vkGetBufferMemoryRequirements(device, buffer, &requirements);
	VkPhysicalDeviceMemoryProperties memory_properties;
	vkGetPhysicalDeviceMemoryProperties(physical, &memory_properties);
	uint32_t type = UINT32_MAX;
	for (uint32_t i = 0; i < memory_properties.memoryTypeCount; i++) {
		if ((requirements.memoryTypeBits & (1u << i)) != 0 &&
		    (memory_properties.memoryTypes[i].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT) != 0) {
			type = i;
			break;
		}
	}
	const VkMemoryAllocateInfo allocate = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = requirements.size,
	                                       .memoryTypeIndex = type};
	VkDeviceMemory             memory;
	CHECK(vkAllocateMemory(device, &allocate, NULL, &memory));
	CHECK(vkBindBufferMemory(device, buffer, memory, 0));
	{
		const VkBufferCreateInfo side_info = {.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = 4096 + 64 * (VkDeviceSize)(MAX_N + 1),
		                                      .usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT};
		CHECK(vkCreateBuffer(device, &side_info, NULL, &side));
		VkMemoryRequirements side_requirements;
		vkGetBufferMemoryRequirements(device, side, &side_requirements);
		const VkMemoryAllocateInfo side_allocate = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
		                                            .allocationSize = side_requirements.size, .memoryTypeIndex = type};
		VkDeviceMemory             side_memory;
		CHECK(vkAllocateMemory(device, &side_allocate, NULL, &side_memory));
		CHECK(vkBindBufferMemory(device, side, side_memory, 0));
	}

	const VkDescriptorSetLayoutBinding    binding     = {.binding = 0, .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
	                                                     .descriptorCount = 1, .stageFlags = VK_SHADER_STAGE_COMPUTE_BIT};
	const VkDescriptorSetLayoutCreateInfo set_info    = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO, .bindingCount = 1,
	                                                     .pBindings = &binding};
	VkDescriptorSetLayout                 set_layout;
	CHECK(vkCreateDescriptorSetLayout(device, &set_info, NULL, &set_layout));
	const VkPushConstantRange        range       = {.stageFlags = VK_SHADER_STAGE_COMPUTE_BIT, .offset = 0, .size = sizeof(struct Push)};
	const VkPipelineLayoutCreateInfo layout_info = {.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO, .setLayoutCount = 1,
	                                                .pSetLayouts = &set_layout, .pushConstantRangeCount = 1, .pPushConstantRanges = &range};
	CHECK(vkCreatePipelineLayout(device, &layout_info, NULL, &layout));
	const VkDescriptorPoolSize       pool_size   = {.type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .descriptorCount = 1};
	const VkDescriptorPoolCreateInfo dpool_info  = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO, .maxSets = 1, .poolSizeCount = 1,
	                                                .pPoolSizes = &pool_size};
	VkDescriptorPool                 dpool;
	CHECK(vkCreateDescriptorPool(device, &dpool_info, NULL, &dpool));
	const VkDescriptorSetAllocateInfo set_allocate = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO, .descriptorPool = dpool,
	                                                  .descriptorSetCount = 1, .pSetLayouts = &set_layout};
	CHECK(vkAllocateDescriptorSets(device, &set_allocate, &set));
	const VkDescriptorBufferInfo buffer_binding = {.buffer = buffer, .offset = 0, .range = VK_WHOLE_SIZE};
	const VkWriteDescriptorSet   write          = {.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = set, .dstBinding = 0,
	                                               .descriptorCount = 1, .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
	                                               .pBufferInfo = &buffer_binding};
	vkUpdateDescriptorSets(device, 1, &write, 0, NULL);

	// PIPES pipelines that differ in their code: the module's last word of the salt constant is patched per pipeline
	for (uint32_t i = 0; i < PIPES; i++) {
		uint32_t* code = malloc(burn_spv_len);
		memcpy(code, burn_spv, burn_spv_len);
		const uint32_t words = burn_spv_len / 4u;
		for (uint32_t w = 5; w + 3 < words;) {   // patch OpConstant 2654435761 (the hash multiplier) -> another odd constant
			const uint32_t op = code[w] & 0xffffu, len = code[w] >> 16u;
			if (len == 0) break;
			if (op == 43 && len == 4 && code[w + 3] == 2654435761u) code[w + 3] = 2654435761u + 2u * i;
			w += len;
		}
		const VkShaderModuleCreateInfo module_info = {.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO, .codeSize = burn_spv_len,
		                                              .pCode = code};
		VkShaderModule                 module;
		CHECK(vkCreateShaderModule(device, &module_info, NULL, &module));
		const VkComputePipelineCreateInfo pipeline_info = {
		    .sType  = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
		    .stage  = {.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, .stage = VK_SHADER_STAGE_COMPUTE_BIT, .module = module,
		               .pName = "main"},
		    .layout = layout};
		CHECK(vkCreateComputePipelines(device, VK_NULL_HANDLE, 1, &pipeline_info, NULL, &pipelines[i]));
		free(code);
	}

	double cpu = 0;
	(void)Run(Seq, 4, iters, &cpu);   // warm up
	const double one = Run(Seq, 1, iters, &cpu);
	printf("one dispatch of one group: GPU %.3f ms (CPU submit->fence %.3f ms)\n\n", one, cpu);
	static const uint32_t counts[] = {1, 2, 4, 8, 16, 32, 64, 128, 256, 512};
	static const char*    names[]  = {"seq", "barrier", "groups", "pipes", "submits", "copy", "copy+bar", "fill"};
	printf("%-8s", "N");
	for (int mode = 0; mode < MODES; mode++) printf(" %12s", names[mode]);
	printf("   (GPU ms for the whole work; in brackets: divided by N * one dispatch)\n");
	for (size_t c = 0; c < sizeof(counts) / sizeof(counts[0]); c++) {
		const uint32_t n = counts[c];
		printf("%-8u", n);
		for (int mode = 0; mode < MODES; mode++) {
			const double gpu = Run((enum Mode)mode, n, iters, &cpu);
			printf(" %7.3f[%4.2f]", gpu, gpu / (n * one));
		}
		printf("\n");
		fflush(stdout);
	}
	// per-dispatch fixed cost: an (almost) empty program
	printf("\nshort program (2 loop steps): GPU ms per dispatch\n");
	for (int mode = 0; mode < MODES; mode++) {
		if (mode == Groups) continue;
		const double gpu = Run((enum Mode)mode, 512, 2, &cpu);
		printf("  %-8s %.2f us per dispatch (512 dispatches %.3f ms, CPU %.3f ms)\n", names[mode], gpu * 1000.0 / 512.0, gpu, cpu);
	}
	const double groups = Run(Groups, 512, 2, &cpu);
	printf("  %-8s %.2f us per group (one dispatch of 512 groups %.3f ms)\n", "groups", groups * 1000.0 / 512.0, groups);
	return 0;
}
