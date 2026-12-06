// Test double at the Windows device boundary. Loaded only from the disposable test copy.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <algorithm>
#include <array>
#include <filesystem>
#include <fstream>
#include <memory>
#include <string>

namespace {
namespace fs = std::filesystem;
constexpr wchar_t id[] = L"fixture-direct-endpoint";
constexpr unsigned frames = 320;
struct Device {
    fs::path root;
    std::ifstream recording;
    ULONGLONG due = 0;
    bool speaking = false;
};
}
#define API extern "C" __declspec(dllexport)
API HRESULT mic_list(void (*visit)(const wchar_t *, const wchar_t *, UINT32)) {
    visit(id, L"Synthetic direct input", 1);
    return S_OK;
}
API HRESULT mic_open(const wchar_t *key, UINT32 channel, Device **handle, UINT32 *rate,
                     UINT32 *channels, UINT32 *capacity, const char **stage) {
    *stage = "find selected endpoint";
    *handle = nullptr;
    if (wcscmp(key, id) || channel) return HRESULT_FROM_WIN32(ERROR_NOT_FOUND);
    std::array<wchar_t, MAX_PATH> root{};
    auto length = GetEnvironmentVariableW(L"DIRECTOR_REHEARSAL_ROOT", root.data(), DWORD(root.size()));
    if (!length || length >= root.size()) return E_ACCESSDENIED;
    auto device = std::make_unique<Device>();
    device->root = root.data();
    if (!fs::exists(device->root / "rehearsal.only")) return E_ACCESSDENIED;
    device->recording.open(device->root / "speech.f32", std::ios::binary);
    if (!device->recording) return E_FAIL;
    *handle = device.release();
    *rate = 16000; *channels = 1; *capacity = frames;
    return S_OK;
}
API HRESULT mic_start(Device *d) { d->due = GetTickCount64() + 20; return S_OK; }
API HRESULT mic_pending(Device *d, UINT32 *n) { *n = GetTickCount64() >= d->due ? frames : 0; return S_OK; }
API HRESULT mic_read(Device *d, float *out, UINT32 capacity, UINT32 *n, BOOL *lost) {
    *n = 0; *lost = FALSE;
    if (capacity < frames) return E_INVALIDARG;
    if (GetTickCount64() < d->due) return S_FALSE;
    d->due += 20;
    std::fill_n(out, frames, 0.f);
    if (!d->speaking) d->speaking = fs::exists(d->root / "speak");
    if (d->speaking && d->recording) d->recording.read(reinterpret_cast<char *>(out), frames * sizeof(float));
    *n = frames;
    return S_OK;
}
API void mic_close(Device *d) { delete d; }
