HIPCC ?= /opt/rocm/bin/hipcc
GPU_ARCH ?= gfx1201

vram_bw_verify: vram_bw_verify.cpp
	$(HIPCC) -O3 --offload-arch=$(GPU_ARCH) $< -o $@

clean:
	rm -f vram_bw_verify
