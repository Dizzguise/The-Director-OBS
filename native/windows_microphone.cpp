// WASAPI shared-mode capture. Each handle belongs to the thread that opened it.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <initguid.h>
#include <mmdeviceapi.h>
#include <audioclient.h>
#include <ksmedia.h>
#include <functiondiscoverykeys_devpkey.h>
#include <wrl/client.h>
#include <algorithm>
#include <memory>
#include <new>

using Microsoft::WRL::ComPtr;
#define API extern "C" __declspec(dllexport)

struct Apartment {
    HRESULT result = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    ~Apartment() { if (SUCCEEDED(result)) CoUninitialize(); }
};

using Visit = void (*)(const wchar_t*, const wchar_t*, UINT32);

API HRESULT mic_list(Visit visit) {
    Apartment com;
    if (FAILED(com.result) && com.result != RPC_E_CHANGED_MODE) return com.result;
    ComPtr<IMMDeviceEnumerator> devices;
    ComPtr<IMMDeviceCollection> active;
    HRESULT hr = CoCreateInstance(__uuidof(MMDeviceEnumerator), nullptr, CLSCTX_INPROC_SERVER,
                                  IID_PPV_ARGS(&devices));
    if (FAILED(hr)) return hr;
    hr = devices->EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE, &active);
    if (FAILED(hr)) return hr;
    UINT count;
    hr = active->GetCount(&count);
    if (FAILED(hr)) return hr;
    for (UINT i = 0; i < count; ++i) {
        ComPtr<IMMDevice> device;
        ComPtr<IPropertyStore> properties;
        LPWSTR id = nullptr;
        if (FAILED(active->Item(i, &device)) || FAILED(device->OpenPropertyStore(STGM_READ, &properties))
            || FAILED(device->GetId(&id))) continue;
        PROPVARIANT name{}, format{};
        if (SUCCEEDED(properties->GetValue(PKEY_Device_FriendlyName, &name)) && name.vt == VT_LPWSTR) {
            UINT32 channels = 0;
            if (SUCCEEDED(properties->GetValue(PKEY_AudioEngine_DeviceFormat, &format))
                && format.vt == VT_BLOB && format.blob.cbSize >= sizeof(WAVEFORMATEX))
                channels = reinterpret_cast<WAVEFORMATEX*>(format.blob.pBlobData)->nChannels;
            visit(id, name.pwszVal, channels);
        }
        PropVariantClear(&name);
        PropVariantClear(&format);
        CoTaskMemFree(id);
    }
    return S_OK;
}

struct Capture {
    Apartment com;  // Destroy COM interfaces first.
    ComPtr<IAudioClient> client;
    ComPtr<IAudioCaptureClient> reader;
    UINT32 channel = 0, channels = 0, capacity = 0;
    LARGE_INTEGER frequency{};
    bool running = false;
    ~Capture() { if (running) client->Stop(); }
};

API HRESULT mic_open(const wchar_t* id, UINT32 channel, Capture** out,
                     UINT32* rate, UINT32* channels, UINT32* capacity, const char** stage) {
    *out = nullptr;
    *stage = "initialize COM";
    std::unique_ptr<Capture> mic(new (std::nothrow) Capture());
    if (!mic) return E_OUTOFMEMORY;
    if (FAILED(mic->com.result) && mic->com.result != RPC_E_CHANGED_MODE) return mic->com.result;
    ComPtr<IMMDeviceEnumerator> devices;
    ComPtr<IMMDevice> device;
    ComPtr<IMMEndpoint> endpoint;
    *stage = "find selected endpoint";
    HRESULT hr = CoCreateInstance(__uuidof(MMDeviceEnumerator), nullptr, CLSCTX_INPROC_SERVER,
                                  IID_PPV_ARGS(&devices));
    if (FAILED(hr)) return hr;
    hr = devices->GetDevice(id, &device);
    if (FAILED(hr)) return hr;
    hr = device.As(&endpoint);
    if (FAILED(hr)) return hr;
    EDataFlow flow;
    hr = endpoint->GetDataFlow(&flow);
    if (FAILED(hr)) return hr;
    if (flow != eCapture) return E_INVALIDARG;

    *stage = "activate microphone";
    hr = device->Activate(__uuidof(IAudioClient), CLSCTX_ALL, nullptr,
                          reinterpret_cast<void**>(mic->client.GetAddressOf()));
    if (FAILED(hr)) return hr;
    *stage = "get shared format";
    WAVEFORMATEX* mix = nullptr;
    hr = mic->client->GetMixFormat(&mix);
    if (FAILED(hr)) return hr;
    WAVEFORMATEXTENSIBLE format{};
    format.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE;
    format.Format.nChannels = mix->nChannels;
    format.Format.nSamplesPerSec = mix->nSamplesPerSec;
    format.Format.wBitsPerSample = 32;
    format.Format.nBlockAlign = mix->nChannels * sizeof(float);
    format.Format.nAvgBytesPerSec = mix->nSamplesPerSec * format.Format.nBlockAlign;
    format.Format.cbSize = sizeof(format) - sizeof(WAVEFORMATEX);
    format.Samples.wValidBitsPerSample = 32;
    format.SubFormat = KSDATAFORMAT_SUBTYPE_IEEE_FLOAT;
    if (mix->wFormatTag == WAVE_FORMAT_EXTENSIBLE && mix->cbSize >= format.Format.cbSize)
        format.dwChannelMask = reinterpret_cast<WAVEFORMATEXTENSIBLE*>(mix)->dwChannelMask;
    CoTaskMemFree(mix);
    *stage = "select microphone channel";
    if (channel >= format.Format.nChannels) return E_INVALIDARG;
    *stage = "open microphone in shared mode";
    hr = mic->client->Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM,
                                 2000000, 0, &format.Format, nullptr);
    if (FAILED(hr)) return hr;
    *stage = "get capture buffer";
    hr = mic->client->GetBufferSize(&mic->capacity);
    if (FAILED(hr)) return hr;
    hr = mic->client->GetService(IID_PPV_ARGS(&mic->reader));
    if (FAILED(hr)) return hr;
    QueryPerformanceFrequency(&mic->frequency);
    mic->channel = channel;
    mic->channels = *channels = format.Format.nChannels;
    *capacity = mic->capacity;
    *rate = format.Format.nSamplesPerSec;
    *out = mic.release();  // Stopped until mic_start is explicitly called.
    return S_OK;
}

API HRESULT mic_start(Capture* mic) {
    HRESULT hr = mic->client->Start();
    mic->running = SUCCEEDED(hr);
    return hr;
}

API HRESULT mic_pending(Capture* mic, UINT32* frames) {
    return mic->client->GetCurrentPadding(frames);
}

API HRESULT mic_read(Capture* mic, float* mono, UINT32 capacity, UINT32* count, BOOL* lost) {
    BYTE* data = nullptr;
    DWORD flags = 0;
    UINT64 timestamp = 0;
    *count = 0;
    *lost = FALSE;
    HRESULT hr = mic->reader->GetBuffer(&data, count, &flags, nullptr, &timestamp);
    if (hr == AUDCLNT_S_BUFFER_EMPTY || FAILED(hr)) return hr;
    if (*count > capacity) {
        mic->reader->ReleaseBuffer(*count);
        return E_UNEXPECTED;
    }
    if (flags & AUDCLNT_BUFFERFLAGS_SILENT) {
        std::fill_n(mono, *count, 0.0f);
    } else {
        const float* input = reinterpret_cast<const float*>(data);
        for (UINT32 i = 0; i < *count; ++i)
            mono[i] = input[i * mic->channels + mic->channel];
    }
    LARGE_INTEGER ticks;
    QueryPerformanceCounter(&ticks);
    double age = static_cast<double>(ticks.QuadPart) / mic->frequency.QuadPart - timestamp / 1e7;
    *lost = (flags & (AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY | AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR))
            || age < -0.005 || age > 0.120;
    return mic->reader->ReleaseBuffer(*count);
}

API void mic_close(Capture* mic) { delete mic; }
