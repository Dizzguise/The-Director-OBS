/* Nonblocking local PCM messages from the OBS source callback on Windows. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define API __declspec(dllexport)
#define MAX_FRAMES 8192
/* libobs media-io/audio-io.h: planar float audio in the OBS output format. */
struct audio_data { unsigned char *data[8]; uint32_t frames; uint64_t timestamp; };
static HANDLE pipe_handle = INVALID_HANDLE_VALUE;
static bool connected;
static uint32_t sequence, input_rate, input_channel, channel_count;
typedef bool (*source_active_fn)(const void *);
static source_active_fn is_active;

/* Called after the source callback is removed (libobs synchronizes removal). */
API void director_close(void)
{
    if (pipe_handle != INVALID_HANDLE_VALUE) {
        DisconnectNamedPipe(pipe_handle);
        CloseHandle(pipe_handle);
    }
    pipe_handle = INVALID_HANDLE_VALUE;
    connected = false;
}

/* Nonblocking handshake: 36-byte ASCII UUID followed by one channel byte. */
API int director_request(const char *pipe_name, char *uuid, uint32_t *channel)
{
    if (pipe_handle == INVALID_HANDLE_VALUE) {
        pipe_handle = CreateNamedPipeA(pipe_name,
            PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_NOWAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1, 65536, 128, 0, NULL);
        if (pipe_handle == INVALID_HANDLE_VALUE) return 0;
    }
    if (!connected) {
        if (!ConnectNamedPipe(pipe_handle, NULL) && GetLastError() != ERROR_PIPE_CONNECTED) {
            if (GetLastError() != ERROR_PIPE_LISTENING) director_close();
            return 0;
        }
        connected = true;
    }
    unsigned char request[37];
    DWORD received = 0;
    if (!ReadFile(pipe_handle, request, sizeof(request), &received, NULL)) {
        if (GetLastError() != ERROR_NO_DATA) director_close();
        else if (!PeekNamedPipe(pipe_handle, NULL, 0, NULL, NULL, NULL)) director_close();
        return 0;
    }
    if (received != sizeof(request)) { director_close(); return 0; }
    for (int i = 0; i < 36; i++) {
        unsigned char c = request[i];
        bool dash = i == 8 || i == 13 || i == 18 || i == 23;
        if (dash ? c != '-' : !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
            director_close();
            return 0;
        }
    }
    memcpy(uuid, request, 36);
    uuid[36] = 0;
    *channel = request[36];
    return 1;
}

API int director_alive(void)
{
    return PeekNamedPipe(pipe_handle, NULL, 0, NULL, NULL, NULL) != 0;
}

API void director_format(uint32_t rate, uint32_t channels, uint32_t channel, source_active_fn active)
{
    input_rate = rate;
    channel_count = channels;
    input_channel = channel;
    is_active = active;
    sequence = 0;
}

/* Wire format: sequence, rate, frames, status, Windows uptime in milliseconds,
 * then exactly one channel of float32 PCM. The counter advances on drops too.
 * status: 1 muted, 2 invalid channel, 3 source inactive, 4 format changed.
 */
struct packet {
    uint32_t sequence, rate, frames, status;
    uint64_t tick;
    float samples[MAX_FRAMES];
};
static void send_packet(const void *samples, uint32_t frames, uint32_t status)
{
    struct packet p;
    p.sequence = ++sequence;
    p.rate = input_rate;
    p.frames = frames;
    p.status = status;
    p.tick = GetTickCount64();
    if (frames) memcpy(p.samples, samples, frames * sizeof(float));
    DWORD written;
    WriteFile(pipe_handle, &p, 24 + frames * sizeof(float), &written, NULL);
}

API void director_error(uint32_t status) { send_packet(NULL, 0, status); }

API void director_audio(void *param, void *source, const struct audio_data *audio, bool muted)
{
    (void)param;
    if (!is_active(source)) { director_error(3); return; }
    if (muted) { director_error(1); return; }
    if (input_channel >= channel_count || input_channel >= 8 || !audio->data[input_channel]) {
        director_error(2);
        return;
    }
    if (!audio->frames || audio->frames > MAX_FRAMES) { ++sequence; return; }
    send_packet(audio->data[input_channel], audio->frames, 0);
}

int director_worker_connected(uint32_t pid)
{
    ULONG client = 0;
    return GetNamedPipeClientProcessId(pipe_handle, &client) && client == pid;
}
