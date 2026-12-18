#!/usr/bin/env python3
"""amd-gpu-map.py — Map AMD GPUs across HIP, Vulkan, DRM, PCIe bus, VRAM/GTT, power, and clocks.

Prevents two classic multi-GPU AMD Linux bugs:
  1. Assigning Vulkan workloads to the Ryzen iGPU because Vulkan and HIP enumerate GPUs in different orders.
  2. Silent amdgpu VRAM -> GTT spillover over PCIe during long-context LLM inference.

Zero external dependencies (stdlib + sysfs + optional amd-smi / vulkaninfo).
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""


def get_hip_map() -> dict:
    """Return {pci_bus_lower: hip_idx} via amd-smi list."""
    out = {}
    if not shutil.which("amd-smi"):
        return out
    try:
        res = subprocess.run(["amd-smi", "list"], capture_output=True, text=True, timeout=10)
        cur_gpu = None
        for line in res.stdout.splitlines():
            m = re.match(r"\s*GPU:\s*(\d+)", line)
            if m:
                cur_gpu = int(m.group(1))
            b = re.search(r"BDF:\s*([0-9a-fA-F:.]+)", line)
            if b and cur_gpu is not None:
                out[b.group(1).lower()] = cur_gpu
    except Exception:
        pass
    return out


def get_vulkan_map() -> dict:
    """Return {pci_bus_hex_byte: vk_idx} via vulkaninfo."""
    out = {}
    vkbin = shutil.which("vulkaninfo")
    if not vkbin:
        return out
    try:
        res = subprocess.run([vkbin], capture_output=True, text=True, timeout=15)
        cur_vk = None
        for line in res.stdout.splitlines():
            m = re.match(r"GPU(\d+):", line.strip())
            if m:
                cur_vk = int(m.group(1))
            b = re.search(r"pciBus\s*=\s*(\d+)", line)
            if b and cur_vk is not None:
                bus_hex = f"{int(b.group(1)):02x}"
                out[bus_hex] = cur_vk
    except Exception:
        pass
    return out


def scan_drm_cards() -> list:
    hip_map = get_hip_map()
    vk_map = get_vulkan_map()
    cards = []
    card_dirs = [p for p in glob.glob("/sys/class/drm/card[0-9]*") if re.match(r"^card\d+$", os.path.basename(p))]
    for card_dir in sorted(card_dirs, key=lambda p: int(os.path.basename(p)[4:])):
        dev = os.path.join(card_dir, "device")
        if read_text(os.path.join(dev, "vendor")) != "0x1002":
            continue
        bdf = os.path.basename(os.path.realpath(dev)).lower()
        bus_hex = bdf.split(":")[1] if ":" in bdf else ""
        hwmons = sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*")))
        hw = hwmons[0] if hwmons else ""

        vram_used = int(read_text(os.path.join(dev, "mem_info_vram_used")) or 0) // (1024 * 1024)
        vram_tot = int(read_text(os.path.join(dev, "mem_info_vram_total")) or 0) // (1024 * 1024)
        gtt_used = int(read_text(os.path.join(dev, "mem_info_gtt_used")) or 0) // (1024 * 1024)
        power_w = int(read_text(os.path.join(hw, "power1_average")) or 0) / 1e6 if hw else 0.0
        cap_w = int(read_text(os.path.join(hw, "power1_cap")) or 0) / 1e6 if hw else 0.0
        mclk = int(read_text(os.path.join(hw, "freq2_input")) or 0) // 1_000_000 if hw else 0
        sclk = int(read_text(os.path.join(hw, "freq1_input")) or 0) // 1_000_000 if hw else 0
        hotspot_c = int(read_text(os.path.join(hw, "temp2_input")) or 0) // 1000 if hw else 0
        link_spd = read_text(os.path.join(dev, "current_link_speed"))
        link_wid = read_text(os.path.join(dev, "current_link_width"))
        dev_id = read_text(os.path.join(dev, "device"))

        cards.append({
            "drm": os.path.basename(card_dir),
            "bdf": bdf,
            "device_id": dev_id,
            "hip": hip_map.get(bdf, -1),
            "vk": vk_map.get(bus_hex, -1),
            "vram_used_mb": vram_used,
            "vram_total_mb": vram_tot,
            "gtt_used_mb": gtt_used,
            "power_w": round(power_w, 1),
            "cap_w": round(cap_w, 1),
            "sclk_mhz": sclk,
            "mclk_mhz": mclk,
            "hotspot_c": hotspot_c,
            "link": f"{link_spd} x{link_wid}" if link_spd else "-",
        })
    return cards


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="Output JSON")
    args = ap.parse_args()
    cards = scan_drm_cards()
    if args.json:
        print(json.dumps(cards, indent=2))
        return 0
    if not cards:
        print("No AMD GPUs found under /sys/class/drm/card*.", file=sys.stderr)
        return 1
    hdr = f"{'DRM':6s} {'PCI BDF':13s} {'HIP':>3s} {'VK':>3s} {'VRAM (MB)':>13s} {'GTT (MB)':>9s} {'Power':>11s} {'SCLK':>6s} {'MCLK':>6s} {'HotC':>5s}"
    print(hdr)
    print("-" * len(hdr))
    for c in cards:
        hip_s = str(c["hip"]) if c["hip"] >= 0 else "-"
        vk_s = str(c["vk"]) if c["vk"] >= 0 else "-"
        warn = " !GTT" if c["vram_total_mb"] >= 4096 and c["gtt_used_mb"] > 500 else ""
        print(
            f"{c['drm']:6s} {c['bdf']:13s} {hip_s:>3s} {vk_s:>3s} "
            f"{c['vram_used_mb']:>6d}/{c['vram_total_mb']:<6d} {c['gtt_used_mb']:>9d} "
            f"{c['power_w']:>5.0f}/{c['cap_w']:<4.0f}W {c['sclk_mhz']:>5d}M {c['mclk_mhz']:>5d}M {c['hotspot_c']:>4d}C{warn}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
