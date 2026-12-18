// vram_bw_verify.cpp — Deterministic 1 GiB HIP VRAM copy + bit-exact pattern verifier.
//
// Measures true effective GDDR6/HBM bandwidth (GB/s) and catches silent GDDR6 ECC retries
// or bit errors when tuning AMD OverDrive MCLK (pp_od_clk_voltage).
//
// Build: hipcc -O3 --offload-arch=gfx1201 vram_bw_verify.cpp -o vram_bw_verify
// Run:   HIP_VISIBLE_DEVICES=0,1,2,3 ./vram_bw_verify 0

#include <hip/hip_runtime.h>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>

__global__ void fill_pattern(uint32_t* a, size_t n) {
    size_t i = blockIdx.x * blockDim.x + threadIdx.x;
    size_t s = gridDim.x * blockDim.x;
    for (; i < n; i += s) a[i] = static_cast<uint32_t>(i * 2654435761u ^ 0xA5A55A5Au);
}

__global__ void copy_kernel(const float4* __restrict__ src, float4* __restrict__ dst, size_t n) {
    size_t i = blockIdx.x * blockDim.x + threadIdx.x;
    size_t s = gridDim.x * blockDim.x;
    for (; i < n; i += s) dst[i] = src[i];
}

__global__ void verify_pattern(const uint32_t* b, size_t n, unsigned long long* errs) {
    size_t i = blockIdx.x * blockDim.x + threadIdx.x;
    size_t s = gridDim.x * blockDim.x;
    unsigned long long local_err = 0;
    for (; i < n; i += s) {
        if (b[i] != static_cast<uint32_t>(i * 2654435761u ^ 0xA5A55A5Au)) ++local_err;
    }
    if (local_err) atomicAdd(errs, local_err);
}

#define HIP_CHECK(expr)                                                                         \
    do {                                                                                        \
        hipError_t _e = (expr);                                                                 \
        if (_e != hipSuccess) {                                                                 \
            std::fprintf(stderr, "HIP error %d (%s) at %s:%d\n", (int)_e, hipGetErrorString(_e), \
                         __FILE__, __LINE__);                                                   \
            return 1;                                                                           \
        }                                                                                       \
    } while (0)

int main(int argc, char** argv) {
    int dev = argc > 1 ? std::atoi(argv[1]) : 0;
    int iters = argc > 2 ? std::atoi(argv[2]) : 25;
    HIP_CHECK(hipSetDevice(dev));

    const size_t bytes = 1024ull * 1024 * 1024;  // 1 GiB src + 1 GiB dst = 2 GiB/iter
    float4 *a = nullptr, *b = nullptr;
    unsigned long long *d_err = nullptr, h_err = 0;

    HIP_CHECK(hipMalloc(&a, bytes));
    HIP_CHECK(hipMalloc(&b, bytes));
    HIP_CHECK(hipMalloc(&d_err, sizeof(unsigned long long)));
    HIP_CHECK(hipMemset(d_err, 0, sizeof(unsigned long long)));

    fill_pattern<<<4096, 256>>>(reinterpret_cast<uint32_t*>(a), bytes / sizeof(uint32_t));
    HIP_CHECK(hipDeviceSynchronize());

    for (int i = 0; i < 3; ++i) copy_kernel<<<4096, 256>>>(a, b, bytes / sizeof(float4));
    HIP_CHECK(hipDeviceSynchronize());

    auto t0 = std::chrono::steady_clock::now();
    for (int i = 0; i < iters; ++i) copy_kernel<<<4096, 256>>>(a, b, bytes / sizeof(float4));
    HIP_CHECK(hipDeviceSynchronize());
    auto t1 = std::chrono::steady_clock::now();

    verify_pattern<<<4096, 256>>>(reinterpret_cast<const uint32_t*>(b), bytes / sizeof(uint32_t), d_err);
    HIP_CHECK(hipMemcpy(&h_err, d_err, sizeof(h_err), hipMemcpyDeviceToHost));

    double sec = std::chrono::duration<double>(t1 - t0).count();
    double gbps = (2.0 * static_cast<double>(bytes) * iters / 1e9) / sec;
    std::printf("GPU%d: %.2f GB/s (iters=%d, bit_errs=%llu)\n", dev, gbps, iters, h_err);

    HIP_CHECK(hipFree(a));
    HIP_CHECK(hipFree(b));
    HIP_CHECK(hipFree(d_err));
    return h_err ? 2 : 0;
}
