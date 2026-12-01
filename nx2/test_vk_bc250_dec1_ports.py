"""Verify December 1st BC-250 / smoothness stack ports:
- Timeless Aether v0.1.2 late-page skip fix (vk_memory.cpp) & GPU write intervals (vk_texture.cpp)
- ReLink-R RX_VK_MSYNC_DIFF (opt-in default 0, 4b38ffe2 zero-overhead bind path, msync_diff.h C++20 unit test)
- ReLink-R RX_VK_GPU_GAPS (opt-in default 0) & meshconv GprofSpan instrumentation
- Rekarina 559b8067 clamped-sampler LOD bias fix (RX_VK_DLSS_BIAS_ALL default 0)
- Rekarina PR #3 RX_VK_PAR_PRIO (opt-in default 0) + Linux SetThreadPriority soft-fail

Run with: python3 -I -B nx2/test_vk_bc250_dec1_ports.py
"""

from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def function(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated function: {signature}")


def py_chunk_hash(data: bytes) -> int:
    assert len(data) == 256
    m64 = (1 << 64) - 1
    m32 = (1 << 32) - 1
    s = 0x48654C697374656E

    def next_k() -> int:
        nonlocal s
        s = (s + 0x9E3779B97F4A7C15) & m64
        z = ((s ^ (s >> 30)) * 0xBF58476D1CE4E5B9) & m64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & m64
        return z ^ (z >> 31)

    keys = [[next_k() for _ in range(4)] for _ in range(8)]
    acc = [next_k() for _ in range(4)]

    def fmix64(k: int) -> int:
        k ^= k >> 33
        k = (k * 0xFF51AFD7ED558CCD) & m64
        k ^= k >> 33
        k = (k * 0xC4CEB9FE1A85EC53) & m64
        k ^= k >> 33
        return k

    def rotl(x: int, r: int) -> int:
        return ((x << r) | (x >> (64 - r))) & m64

    for stripe in range(8):
        words = [int.from_bytes(data[stripe * 32 + i * 8 : stripe * 32 + (i + 1) * 8], "little") for i in range(4)]
        for i in range(4):
            dk = words[i] ^ keys[stripe][i]
            prod = ((dk & m32) * (dk >> 32)) & m64
            acc[i] = (acc[i] + words[i ^ 1] + prod) & m64

    return fmix64(acc[0] ^ rotl(acc[1], 29) ^ fmix64((acc[2] + rotl(acc[3], 47) + 0x9E3779B97F4A7C15) & m64))


def test_msync_diff_cpp() -> None:
    cxx = shutil.which("clang++") or shutil.which("g++")
    assert cxx, "no C++ compiler found"

    chunk_a = bytes((i * 37 + 11) & 0xFF for i in range(256))
    chunk_b = bytearray(chunk_a)
    chunk_b[0:8], chunk_b[8:16] = chunk_b[8:16], chunk_b[0:8]  # swap two words: order sensitivity
    expected_a = py_chunk_hash(chunk_a)
    expected_b = py_chunk_hash(bytes(chunk_b))
    assert expected_a != expected_b

    cpp = rf'''
#include <cstdint>
#include <cstdio>
#include <cstring>
#include "msync_diff.h"

int main() {{
    uint8_t ca[256], cb[256];
    for (int i = 0; i < 256; i++) ca[i] = (uint8_t)((i * 37 + 11) & 0xff);
    std::memcpy(cb, ca, 256);
    for (int i = 0; i < 8; i++) {{ uint8_t t = cb[i]; cb[i] = cb[i + 8]; cb[i + 8] = t; }}

    const uint64_t ha = msync_diff::chunk_hash(ca);
    const uint64_t has = msync_diff::chunk_hash_scalar(ca);
    const uint64_t hb = msync_diff::chunk_hash(cb);
    if (ha != has || ha != {expected_a}ull) {{
        std::printf("hash mismatch A: got %llu vs scalar %llu vs py %llu\n",
                    (unsigned long long)ha, (unsigned long long)has, {expected_a}ull);
        return 1;
    }}
    if (hb != {expected_b}ull || hb == ha) {{
        std::printf("hash mismatch B: got %llu vs py %llu\n", (unsigned long long)hb, {expected_b}ull);
        return 2;
    }}

    uint8_t page0[4096] = {{}}, page1[4096] = {{}};
    std::memcpy(page0 + 2 * 256, ca, 256);
    std::memcpy(page1 + 2 * 256, cb, 256);   // chunk 2 differs
    std::memcpy(page1 + 7 * 256, ca, 256);   // chunk 7 differs
    uint64_t h0[msync_diff::kChunks], h1[msync_diff::kChunks];
    msync_diff::page_hash(page0, h0);
    msync_diff::page_hash(page1, h1);

    const uint32_t m1 = msync_diff::changed_mask(h0, h1, 1);
    const uint32_t m2 = msync_diff::changed_mask(h0, h1, 2);
    const uint32_t m4 = msync_diff::changed_mask(h0, h1, 4);
    const uint32_t m16 = msync_diff::changed_mask(h0, h1, 16);
    if (m1 != ((1u << 2) | (1u << 7))) return 3;
    if (m2 != ((3u << 2) | (3u << 6))) return 4;
    if (m4 != (0xfu | (0xfu << 4))) return 5;
    if (m16 != 0xffffu) return 6;

    uint32_t off[8] = {{}}, len[8] = {{}};
    const int n = msync_diff::mask_runs((1u << 2) | (1u << 3) | (1u << 7), off, len);
    if (n != 2 || off[0] != 512 || len[0] != 512 || off[1] != 7 * 256 || len[1] != 256) return 7;
    return 0;
}}
'''
    with tempfile.TemporaryDirectory(prefix="msync-diff-test-") as tmp:
        src = Path(tmp) / "test.cpp"
        exe = Path(tmp) / "test.exe"
        src.write_text(cpp, encoding="utf-8")
        subprocess.run([cxx, "-std=c++20", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-I" + str(ROOT / "gpu" / "vk"), str(src), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True)


def test_linux_set_thread_priority(win32_posix: str) -> None:
    cc = shutil.which("clang") or shutil.which("gcc")
    assert cc, "no C compiler found"
    stp_body = function(win32_posix, "BOOL SetThreadPriority(HANDLE h, int p) {")
    c_src = rf'''
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <unistd.h>

typedef int BOOL;
typedef void* HANDLE;
typedef unsigned int DWORD;
#define TRUE 1
#define FALSE 0
#define ERROR_INVALID_HANDLE 6
#define THREAD_PRIORITY_IDLE -15
#define THREAD_PRIORITY_LOWEST -2
#define THREAD_PRIORITY_BELOW_NORMAL -1
#define THREAD_PRIORITY_NORMAL 0
#define THREAD_PRIORITY_ABOVE_NORMAL 1
#define THREAD_PRIORITY_HIGHEST 2

typedef struct {{ pid_t tid; int priority, nice; }} HThread;
static HThread g_self;
static DWORD last_error;
static HThread* thread_of(HANDLE h) {{ return h == (HANDLE)(long)-2 ? &g_self : (HThread*)h; }}

{stp_body}

int main(void) {{
    assert(SetThreadPriority(NULL, 0) == FALSE && last_error == ERROR_INVALID_HANDLE);
    g_self.tid = (pid_t)syscall(SYS_gettid);
    g_self.nice = getpriority(PRIO_PROCESS, (id_t)g_self.tid);
    // Raising must succeed or fail softly (return TRUE, never crash)
    assert(SetThreadPriority((HANDLE)(long)-2, THREAD_PRIORITY_ABOVE_NORMAL) == TRUE);
    assert(SetThreadPriority((HANDLE)(long)-2, THREAD_PRIORITY_HIGHEST) == TRUE);
    assert(SetThreadPriority((HANDLE)(long)-2, THREAD_PRIORITY_NORMAL) == TRUE);
    // Lowering to BELOW_NORMAL sets nice >= 5
    assert(SetThreadPriority((HANDLE)(long)-2, THREAD_PRIORITY_BELOW_NORMAL) == TRUE);
    int n = getpriority(PRIO_PROCESS, (id_t)g_self.tid);
    if (n < 5) {{
        fprintf(stderr, "expected nice >= 5 after BELOW_NORMAL, got %d\\n", n);
        return 1;
    }}
    return 0;
}}
'''
    with tempfile.TemporaryDirectory(prefix="posix-prio-test-") as tmp:
        src = Path(tmp) / "prio.c"
        exe = Path(tmp) / "prio"
        src.write_text(c_src, encoding="utf-8")
        subprocess.run([cc, "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True)


def main() -> None:
    vk_memory = (ROOT / "gpu" / "vk" / "vk_memory.cpp").read_text(encoding="utf-8")
    # 1. Timeless Aether v0.1.2 late-page skip fix
    assert "RX_VK_LATE_LEARN" in function(vk_memory, "uint32_t late_learn_n()")
    assert "RX_VK_LATE_RECHECK" in function(vk_memory, "uint32_t late_recheck()")
    late_empty = function(vk_memory, "bool late_mask_empty(uint32_t page) {")
    assert "RX_VK_LATE_SKIP_LEARNED" in late_empty
    assert "RX_VK_LATE_RELEARN_MAX" in late_empty
    assert "it->second.blocks = ~0ull;" in late_empty
    assert "late_masks_forget(lo, hi);" in function(vk_memory, "void memory_guest_release(uint64_t lo, uint64_t hi) {")
    assert "RX_VK_LOG_LATE_LEARN" in function(vk_memory, "void late_mask_learn(uint32_t page, const uint8_t* before, const uint8_t* after) {")

    # 2. RX_VK_MSYNC_DIFF opt-in default 0 + zero-overhead =0 path (4b38ffe2)
    diff_fn = function(vk_memory, "int diff_mode() {")
    assert "std::atomic<int> cached{-1};" in diff_fn
    assert "std::call_once(" in diff_fn
    assert 'getenv("RX_VK_MSYNC_DIFF")' in diff_fn
    assert "std::clamp(atoi(e), 0, 2) : 0;" in diff_fn
    bind_fn = function(vk_memory, "BufferRef gpu_buffer_bind(uint64_t gpu, uint64_t size, bool written) {")
    assert "if (written && size && diff_mode())" in bind_fn
    assert "if (!size || !diff_mode() || guest >= (1ull << 40)) return;" in function(vk_memory, "void diff_gpu_wrote(uint64_t guest, uint64_t size) {")
    msync_fn = function(vk_memory, "void mirror_sync(Pool& p) {")
    assert "if (dmode) dlk.lock();" in msync_fn
    assert "const auto d_t0 = dmode ? std::chrono::steady_clock::now()" in msync_fn

    test_msync_diff_cpp()

    # 3. RX_VK_GPU_GAPS (default off = 0) & meshconv spans
    vk_replay = (ROOT / "gpu" / "vk" / "vk_replay.cpp").read_text(encoding="utf-8")
    gaps_fn = function(vk_replay, "bool gpu_gaps_on() {")
    assert 'getenv("RX_VK_GPU_GAPS") && atoi(getenv("RX_VK_GPU_GAPS")) != 0;' in gaps_fn
    assert "if (!gpu_gaps_on()) return;" in function(vk_replay, "void gpu_time_collect(Recording& r) {")
    assert "if (!gpu_gaps_on() || !ts_pool) return;" in function(vk_replay, "void gpu_time_upload_begin(Recording& r) {")

    vk_draw = (ROOT / "gpu" / "vk" / "vk_draw.cpp").read_text(encoding="utf-8")
    assert 'GprofSpan gp(cmd, "meshconv (an indirect mesh draw\'s arguments -> {count, 1, 1}, with its barriers)");' in function(
        vk_draw, "bool mesh_indirect_convert(VkCommandBuffer cmd, const DrawArgs& d) {"
    )
    assert 'GprofSpan gp(cmd, "meshconv batch (the indirect mesh draws\' arguments after a barrier of the game\'s, with its barriers)");' in function(
        vk_draw, "void mesh_convert_ahead(VkCommandBuffer cmd, const MeshDraw* draws, size_t count) {"
    )

    # 4. Rekarina 559b8067 clamped-sampler LOD bias fix
    sm_fn = function(vk_draw, "VkSampler sampler_make(int id, bool compare) {")
    assert "p.ws == NVN_WRAP_MODE_REPEAT || p.ws == NVN_WRAP_MODE_MIRRORED_REPEAT" in sm_fn
    assert "p.wt == NVN_WRAP_MODE_REPEAT || p.wt == NVN_WRAP_MODE_MIRRORED_REPEAT" in sm_fn
    assert 'getenv("RX_VK_DLSS_BIAS_ALL")' in sm_fn
    assert "e && atoi(e) > 0;" in sm_fn
    assert "(rep_s || rep_t || bias_all)" in sm_fn

    # 5. Rekarina PR #3 RX_VK_PAR_PRIO (opt-in default 0) + Linux SetThreadPriority soft-fail
    par_fn = function(vk_replay, "void par_worker_main() {")
    assert 'getenv("RX_VK_PAR_PRIO")' in par_fn
    assert "std::clamp(atoi(e), 0, 2) : 0;" in par_fn
    assert "if (par_prio > 0) SetThreadPriority(GetCurrentThread(), par_prio > 1 ? THREAD_PRIORITY_HIGHEST : THREAD_PRIORITY_ABOVE_NORMAL);" in par_fn
    assert "if (par_prio > 0) SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_NORMAL);" in par_fn

    win32_posix = (ROOT / "host" / "posix" / "win32_posix.c").read_text(encoding="utf-8")
    stp_fn = function(win32_posix, "BOOL SetThreadPriority(HANDLE h, int p) {")
    assert "p >= THREAD_PRIORITY_HIGHEST ? -10" in stp_fn
    assert "p >= THREAD_PRIORITY_ABOVE_NORMAL ? -5" in stp_fn
    assert "errno == EPERM || errno == EACCES" in stp_fn
    assert "else if (nice != t->nice)" in stp_fn
    test_linux_set_thread_priority(win32_posix)

    # 6. HeyListen 9156fa10 opt-in HOS_GUEST_HUGE=1 on memfd guest window
    hos_main = (ROOT / "host" / "hos_main.c").read_text(encoding="utf-8")
    rg_fn = function(hos_main, "static int reserve_guest(void) {")
    assert 'getenv("HOS_GUEST_HUGE") && atoi(getenv("HOS_GUEST_HUGE")) != 0' in rg_fn
    assert "MADV_HUGEPAGE" in rg_fn
    assert "madvise(p, GUEST_SPACE, huge_adv)" in rg_fn

    print("vk_bc250_dec1_ports: ok")


if __name__ == "__main__":
    main()
