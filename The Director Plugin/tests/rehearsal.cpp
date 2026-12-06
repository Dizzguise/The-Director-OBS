// Built only into a disposable portable OBS copy. None of this module ships.
#include <obs-module.h>
#include <obs-frontend-api.h>
#include <browser-panel.hpp>
#include <util/config-file.h>
#include <util/platform.h>
#include <QApplication>
#include <QComboBox>
#include <QDir>
#include <QDockWidget>
#include <QFile>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QMainWindow>
#include <QPushButton>
#include <QTabWidget>
#include <QTimer>
#include <algorithm>
#include <array>
#include <cstring>
#include <atomic>
#include <thread>
#ifdef __APPLE__
#include <pthread/qos.h>
#endif
#include "media-rehearsal.hpp"

OBS_DECLARE_MODULE()
namespace {
QString root;
#ifdef __APPLE__
constexpr char fixtureInput[] = "coreaudio_input_capture_v9000";
constexpr char fixtureKind[] = "coreaudio_input_capture";
constexpr char binSuffix[] = "/OBS.app/Contents/MacOS";
#else
constexpr char fixtureInput[] = "wasapi_input_capture";
constexpr char fixtureKind[] = "wasapi_input_capture";
constexpr char binSuffix[] = "/bin/64bit";
#endif
QTimer *tick = nullptr;
obs_scene_t *intro = nullptr, *guest = nullptr;
OBSSceneAutoRelease renameDecoy;
obs_source_t *mic = nullptr;
QByteArray speech;
std::atomic_bool speak{false}, feeding{false};
std::thread feeder;

void stopFeeder() {
    feeding = false;
    if (feeder.joinable()) feeder.join();
}

void startFeeder() {
    if (!mic) return;
    feeding = true;
    feeder = std::thread([] {
        qsizetype position = 0;
#ifdef __APPLE__
        pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
#endif
        const uint64_t start = os_gettime_ns();
        uint64_t next = start;
        uint64_t maxGap = 0, previous = start, blocks = 0;
        while (feeding) {
            std::array<float,320> samples{};
            if (speak && position < speech.size()) {
                auto n = std::min<qsizetype>(sizeof(samples), speech.size() - position);
                memcpy(samples.data(), speech.constData() + position, n);
                position += n;
            }
            obs_source_audio frame{};
            frame.data[0] = reinterpret_cast<uint8_t *>(samples.data());
            frame.frames = 320;
            frame.speakers = SPEAKERS_MONO;
            frame.format = AUDIO_FORMAT_FLOAT_PLANAR;
            frame.samples_per_sec = 16000;
            // A device's sample clock keeps moving while the OS delays its callback.
            // Deliver missed periods with their original timestamps on the next wake.
            const uint64_t now = os_gettime_ns();
            frame.timestamp = next;
            maxGap = std::max(maxGap, now - previous);
            previous = now;
            obs_source_output_audio(mic, &frame);
            ++blocks;
            next = start + blocks * 20000000;
            if (next > now) os_sleepto_ns(next);
        }
        blog(LOG_INFO, "[Director rehearsal] Synthetic source sent %lld speech bytes in %llu audio blocks over %llu ms; longest interval %llu ms.",
             static_cast<long long>(position), static_cast<unsigned long long>(blocks),
             static_cast<unsigned long long>((os_gettime_ns() - start) / 1000000),
             static_cast<unsigned long long>(maxGap / 1000000));
    });
}

void mark(const char *name) {
    QFile f(QDir(root).filePath(name)); if (f.open(QIODevice::WriteOnly)) f.write("ok");
}

bool selectFade(int duration) {
    obs_frontend_source_list transitions{};
    obs_frontend_get_transitions(&transitions);
    bool selected = false;
    for (size_t index = 0; index < transitions.sources.num; ++index) {
        auto *transition = transitions.sources.array[index];
        if (qstrcmp(obs_source_get_unversioned_id(transition), "fade_transition") != 0) continue;
        obs_frontend_set_current_transition(transition);
        selected = true;
        break;
    }
    obs_frontend_source_list_free(&transitions);
    if (selected) obs_frontend_set_transition_duration(duration);
    return selected;
}

struct ProgramGateFixture {
    OBSSceneAutoRelease story, camera;
    OBSSourceAutoRelease clip;
    QPushButton *arm = nullptr;
    int stage = 0;

    bool setup(QDockWidget *dock, bool voiceMediaReturn) {
        story = obs_scene_create("Rehearsal Short Clip");
        camera = obs_scene_create("Rehearsal Camera");
        OBSDataAutoRelease settings = obs_data_create();
        obs_data_set_bool(settings, "is_local_file", true);
        obs_data_set_bool(settings, "restart_on_activate", true);
        obs_data_set_bool(settings, "looping", false);
        obs_data_set_string(settings, "local_file", (root + "/short-clip.mp4").toUtf8());
        clip = obs_source_create("ffmpeg_source", "Rehearsal Short Video", settings, nullptr);
        if (!story || !camera || !clip || !mic) return false;
        obs_scene_add(story, mic);
        obs_scene_add(camera, mic);
        obs_scene_add(story, clip);
        obs_source_set_audio_mixers(clip, 0);
        obs_frontend_set_preview_program_mode(true);
        if (!selectFade(voiceMediaReturn ? 6000 : 3000)) return false;
        auto *edit = dock->findChild<QPushButton *>("directorMediaSettings");
        auto *scenes = dock->findChild<QComboBox *>("directorMediaScene");
        auto *target = dock->findChild<QComboBox *>("directorMediaTarget");
        auto *save = dock->findChild<QPushButton *>("directorMediaSaveEnable");
        arm = dock->findChild<QPushButton *>("directorMediaEnable");
        if (!edit || !scenes || !target || !save || !arm) return false;
        edit->click();
        scenes->setCurrentIndex(scenes->findText("Rehearsal Short Clip"));
        target->setCurrentIndex(target->findText(voiceMediaReturn ? "Return to previous Program scene" : "Rehearsal Camera"));
        if (!save->isEnabled()) return false;
        save->click();
        return arm->isChecked();
    }

    void observe(bool voiceMediaReturn) {
        OBSSourceAutoRelease transition = obs_get_output_source(0);
        if (!transition) return;
        OBSSourceAutoRelease from = obs_transition_get_source(transition, OBS_TRANSITION_SOURCE_A);
        OBSSourceAutoRelease to = obs_transition_get_source(transition, OBS_TRANSITION_SOURCE_B);
        auto matches = [](obs_source_t *source, const char *name) {
            return source && qstrcmp(obs_source_get_name(source), name) == 0;
        };
        const float time = obs_transition_get_time(transition);
        const bool settled = !to && (time <= 0.0f || time >= 1.0f);
        if (voiceMediaReturn) {
            if (stage == 0 && matches(from, "Rehearsal Intro") && matches(to, "Rehearsal Short Clip") &&
                obs_source_media_get_state(clip) == OBS_MEDIA_STATE_ENDED) {
                mark("clip-ended-during-fade");
                ++stage;
            } else if (stage == 1 && matches(from, "Rehearsal Short Clip") && matches(to, "Rehearsal Intro")) {
                mark("previous-program-return-active");
                ++stage;
            } else if (stage == 2 && settled && matches(from, "Rehearsal Intro") && arm->isChecked()) {
                mark("previous-program-return-settled");
                ++stage;
            }
            return;
        }
        switch (stage) {
        case 0:
            if (settled && matches(from, "Rehearsal Intro") && QFile::exists(root + "/start-clip")) {
                obs_frontend_set_current_preview_scene(obs_scene_get_source(story));
                obs_frontend_preview_program_trigger_transition();
                ++stage;
            }
            break;
        case 1:
            if (matches(from, "Rehearsal Intro") && matches(to, "Rehearsal Short Clip") &&
                obs_source_media_get_state(clip) == OBS_MEDIA_STATE_ENDED) {
                mark("clip-ended-during-fade");
                ++stage;
            }
            break;
        case 2:
            if (matches(from, "Rehearsal Short Clip")) {
                // A can hold the settled clip while B receives the subsequent Camera request.
                mark("clip-program-settled");
                ++stage;
            }
            break;
        case 3:
            if (settled && matches(from, "Rehearsal Camera")) {
                // Exercise a native Take that outlives the old five-second confirmation budget.
                obs_frontend_set_transition_duration(6000);
                mark("media-cut-settled");
                ++stage;
            }
            break;
        case 4:
            if (matches(from, "Rehearsal Camera") && matches(to, "Rehearsal Guest")) {
                mark("voice-fade-active");
                ++stage;
            }
            break;
        case 5:
            if (settled && matches(from, "Rehearsal Guest") && arm->isChecked()) {
                mark("voice-cut-settled");
                ++stage;
            }
            break;
        case 6:
            if (settled && QFile::exists(root + "/start-emergency-fade")) {
                obs_frontend_set_current_scene(obs_scene_get_source(camera));
                ++stage;
            }
            break;
        case 7:
            if (matches(from, "Rehearsal Guest") && matches(to, "Rehearsal Camera")) {
                mark("emergency-fade-active");
                ++stage;
            }
            break;
        case 8:
            if (!arm->isChecked() && !arm->isEnabled()) {
                mark("native-emergency-locked");
                ++stage;
            }
            break;
        case 9:
            if (settled && matches(from, "Rehearsal Camera")) {
                mark("native-emergency-program-settled");
                ++stage;
            }
            break;
        case 10:
            if (!arm->isChecked() && arm->isEnabled()) {
                mark("native-emergency-reset");
                ++stage;
            }
            break;
        }
    }

    void release() {
        clip = nullptr;
        story = nullptr;
        camera = nullptr;
    }
} programGateFixture;

constexpr char breakHotkeyName[] = "TheDirector.TakeBreak";
obs_hotkey_id findBreakHotkey() {
    obs_hotkey_id result = OBS_INVALID_HOTKEY_ID;
    obs_enum_hotkeys([](void *data, obs_hotkey_id id, obs_hotkey_t *hotkey) {
        if (std::strcmp(obs_hotkey_get_name(hotkey), breakHotkeyName) != 0) return true;
        *static_cast<obs_hotkey_id *>(data) = id;
        return false;
    }, &result);
    return result;
}
void checkRestoredBreak(QMainWindow *main, QDockWidget *dock) {
    if (QFile::exists(root + "/direct.only")) {
        OBSDataArrayAutoRelease bindings = obs_hotkey_save(findBreakHotkey());
        OBSDataAutoRelease binding = obs_data_array_item(bindings, 0);
        if (obs_data_array_count(bindings) != 1 || !binding ||
            std::strcmp(obs_data_get_string(binding, "key"), "OBS_KEY_F23") != 0) {
            mark("break-hotkey-restore-failed"); main->close(); return;
        }
    }
    auto *choices = dock->findChild<QComboBox *>("directorBreakScene");
    auto *take = dock->findChild<QPushButton *>("directorTakeBreak");
    OBSSourceAutoRelease renamed = obs_get_source_by_name("Break rehearsal renamed");
    if (!choices || !take || !renamed || !take->isEnabled() ||
        choices->currentText() != "Break rehearsal renamed" ||
        choices->currentData().toByteArray() != obs_source_get_uuid(renamed)) {
        mark("break-restore-failed"); main->close(); return;
    }
    obs_source_remove(renamed);
    QTimer::singleShot(300, main, [main,choices,take] {
        if (!take->isEnabled() && choices->currentText() == "Break scene unavailable")
            mark("break-restore-confirmed");
        else mark("break-delete-failed");
        main->close();
    });
}
void setup() {
    // Never drive a user's OBS instance, even if someone manually loads this test DLL.
    if (QDir::cleanPath(QCoreApplication::applicationDirPath()) != QDir::cleanPath(root + binSuffix)
        || !QFile::exists(root + "/rehearsal.only")) return;
    auto *main = static_cast<QMainWindow *>(obs_frontend_get_main_window());
    auto *dock = main->findChild<QDockWidget *>("the-director.controls");
    if (!dock) { mark("missing-dock"); return; }
    if (dock->findChild<QTabWidget *>("directorWorkspace")) {
        blog(LOG_ERROR, "[Director rehearsal] Removed show-management workspace still mounted");
        main->close();
        return;
    }
    if (QFile::exists(root + "/last-seconds.mp4")) { media_test::run(root,main,dock); return; }
    if (QFile::exists(root + "/break-restore.only")) { checkRestoredBreak(main,dock); return; }
    auto *breakChoices = dock->findChild<QComboBox *>("directorBreakScene");
    auto *takeBreak = dock->findChild<QPushButton *>("directorTakeBreak");
    auto *mediaArm = dock->findChild<QPushButton *>("directorMediaEnable");
    if (!breakChoices || !takeBreak || !mediaArm || takeBreak->isEnabled() || !breakChoices->currentData().toByteArray().isEmpty()) {
        mark("break-default-failed"); return;
    }
    intro = obs_scene_create("Rehearsal Intro"); guest = obs_scene_create("Rehearsal Guest");
    if (!intro || !guest) { mark("missing-fixture"); return; }
    const bool direct = QFile::exists(root + "/direct.only");
    const auto breakHotkey = findBreakHotkey();
    OBSDataArrayAutoRelease bindings = obs_hotkey_save(breakHotkey);
    if (breakHotkey == OBS_INVALID_HOTKEY_ID || obs_data_array_count(bindings)) {
        mark("break-hotkey-default-failed"); return;
    }
    QJsonObject input;
    if (direct) {
        input = {{"name","Synthetic direct input"},{"endpoint_id","fixture-direct-endpoint"},
                 {"mode","device"},{"hostapi","Windows WASAPI"},{"channel",0}};
    } else {
        mic = obs_source_create(fixtureInput, "Synthetic rehearsal voice", nullptr, nullptr);
        if (!mic) { mark("missing-fixture"); return; }
        obs_scene_add(intro, mic); obs_scene_add(guest, mic);
        input = {{"uuid",obs_source_get_uuid(mic)},{"mode","obs"},{"name","Synthetic rehearsal voice"},{"channel",0}};
    }
    obs_frontend_set_current_scene(obs_scene_get_source(intro));
    const bool programGates = QFile::exists(root + "/program-gates.only");
    const bool voiceMediaReturn = QFile::exists(root + "/voice-media-return.only");
    const bool renameWhileListening = QFile::exists(root + "/voice-rename-live.only");
    const bool renameWhileStopped = QFile::exists(root + "/voice-rename-restart.only");
    if ((programGates || voiceMediaReturn) && !programGateFixture.setup(dock, voiceMediaReturn)) {
        mark("program-gates-setup-failed"); return;
    }
    const char *cueScene = voiceMediaReturn ? "Rehearsal Short Clip" : "Rehearsal Guest";
    BPtr<char> path = obs_module_get_config_path(obs_get_module("the-director"), "config.json");
    QFile config(QString::fromUtf8(path.Get()));
    QDir().mkpath(QFileInfo(config).absolutePath());
    if (config.exists() || !config.open(QIODevice::WriteOnly)) { mark("unexpected-config"); return; }
    config.write(QJsonDocument(QJsonObject{
        {"input_device",input},
        {"override_seconds",programGates ? 1 : 10},
        {"require_wake_phrase",false},{"mappings",QJsonArray{QJsonObject{{"phrase","our guest tonight"},{"scene",cueScene}}}}
    }).toJson()); config.close();
    QFile wav(root + "/speech.f32"); if (wav.open(QIODevice::ReadOnly)) speech = wav.readAll();
    if (speech.isEmpty()) { mark("missing-speech"); return; }
    dock->show();
    auto *button = dock->findChild<QPushButton *>("directorVoiceStart");
    if (!button || button->text() != "Start Director") { mark("missing-start"); return; }
    button->click();
    tick = new QTimer(main); tick->setTimerType(Qt::PreciseTimer);
    QObject::connect(tick, &QTimer::timeout, main, [=,breakPhase=0,renamePhase=0]() mutable {
        if (!speak) speak = QFile::exists(root + "/speak");
        if (programGates || voiceMediaReturn) programGateFixture.observe(voiceMediaReturn);
        if (renameWhileListening || renameWhileStopped) {
            if (renamePhase == 0 && QFile::exists(root + "/rename-guest")) {
                if (renameWhileStopped) button->click();
                ++renamePhase;
            }
            if (renamePhase == 1 && (!renameWhileStopped || button->text() == "Start Director")) {
                obs_source_set_name(obs_scene_get_source(guest), "Rehearsal Guest Renamed");
                renameDecoy = obs_scene_create("Rehearsal Guest");
                obs_frontend_save();
                mark(renameDecoy ? "guest-renamed" : "rename-fixture-failed");
                ++renamePhase;
            }
            if (renameWhileStopped && renamePhase == 2) {
                if (!QFile::exists(root + "/restart-voice")) return;
                button->click();
                ++renamePhase;
            }
        }
        for (auto *w : dock->findChildren<QWidget *>()) {
            if (!w->inherits("QCefWidget")) continue;
            static_cast<QCefWidget *>(w)->executeJavaScript(QString(R"JS(
                (() => {
                    if (window.rehearsalCuePhase === 'passed') {
                        const enable = document.getElementById('enable');
                        if (enable && !enable.disabled && enable.textContent === 'Enable') {
                            window.rehearsalCuePhase = 'enabling';
                            enable.click();
                        }
                        return;
                    }
                    if (window.rehearsalCuePhase) return;
                    const settings = document.getElementById('save-state');
                    const phrase = document.getElementById('cue-check-phrase');
                    const submit = document.getElementById('cue-check-submit');
                    const result = document.getElementById('cue-check-result');
                    if (!settings || settings.textContent !== 'Settings loaded' || !phrase || !submit || !result) return;
                    window.rehearsalCuePhase = 'checking';
                    const pausedOnIntro = (status) => !status.enabled && status.scene === 'Rehearsal Intro';
                    const getStatus = () => api('/api/status');
                    (async () => {
                        if (!pausedOnIntro(await getStatus())) return;
                        document.getElementById('cue-check').open = true;
                        phrase.focus();
                        phrase.value = 'our guest tonight';
                        phrase.dispatchEvent(new Event('input', {bubbles: true}));
                        const observer = new MutationObserver(async () => {
                            if (!result.textContent.includes('%1') ||
                                !result.textContent.includes('in the current OBS scene collection')) return;
                            observer.disconnect();
                            if (pausedOnIntro(await getStatus())) window.rehearsalCuePhase = 'passed';
                        });
                        observer.observe(result, {childList: true, subtree: true});
                        submit.click();
                    })();
                })();
            )JS").arg(renameWhileStopped && renamePhase == 3 ? "Rehearsal Guest Renamed" : cueScene).toStdString());
            break;
        }
        if (QFile::exists(root + "/stop")) {
            OBSSourceAutoRelease current = obs_frontend_get_current_scene();
            if (breakPhase == 0 && button->text() == "Stop Director") {
                const int index = breakChoices->findData(QByteArray(obs_source_get_uuid(obs_scene_get_source(intro))));
                if (index < 1) { mark("break-scene-missing"); return; }
                breakChoices->setCurrentIndex(index);
                QMetaObject::invokeMethod(breakChoices, "activated", Qt::DirectConnection, Q_ARG(int,index));
                // Simulate the media arm state to check the native break clears it.
                mediaArm->setChecked(true);
                if (direct) {
                    obs_hotkey_trigger_routed_callback(breakHotkey, true);
                    // Reconfigure before the queued press is handled. The old press must be ignored.
                    QMetaObject::invokeMethod(breakChoices, "activated", Qt::DirectConnection, Q_ARG(int,0));
                    breakChoices->setCurrentIndex(index);
                    QMetaObject::invokeMethod(breakChoices, "activated", Qt::DirectConnection, Q_ARG(int,index));
                    obs_hotkey_trigger_routed_callback(breakHotkey, false);
                    breakPhase = -1;
                } else {
                    takeBreak->click();
                    if (mediaArm->isChecked()) { mark("break-media-still-armed"); return; }
                    ++breakPhase;
                }
            } else if (breakPhase == -1) {
                if (button->text() != "Stop Director" || current != obs_scene_get_source(guest) || !mediaArm->isChecked()) {
                    mark("break-stale-hotkey-fired"); return;
                }
                obs_hotkey_trigger_routed_callback(breakHotkey, true);
                breakPhase = 1;
            } else if (breakPhase == 1 && button->text() == "Start Director" && current == obs_scene_get_source(intro)) {
                obs_frontend_set_current_scene(obs_scene_get_source(guest));
                obs_source_set_name(obs_scene_get_source(intro), "Break rehearsal renamed");
                obs_frontend_save();
                ++breakPhase;
            } else if (breakPhase == 2 && current == obs_scene_get_source(guest) &&
                       button->text() == "Start Director" && !mediaArm->isChecked()) {
                if (direct) {
                    // Write the same profile payload as OBS Settings without injecting a keyboard event.
                    auto *profile = obs_frontend_get_profile_config();
                    config_set_string(profile, "Hotkeys", breakHotkeyName,
                                      R"({"bindings":[{"key":"OBS_KEY_F23"}]})");
                    if (config_save(profile) != CONFIG_SUCCESS) { mark("break-hotkey-save-failed"); return; }
                }
                mark("break-confirmed");
                ++breakPhase;
            }
        }
        if (QFile::exists(root + "/quit")) { tick->stop(); main->close(); }
    });
    // Hardware delivers independently of the GUI event loop, including on a headless Mac.
    startFeeder();
    tick->start(100);
    mark("started");
}
void event(obs_frontend_event e, void *) {
    if (e == OBS_FRONTEND_EVENT_FINISHED_LOADING) QTimer::singleShot(400, qApp, setup);
    if (e == OBS_FRONTEND_EVENT_SCENE_CHANGED && guest) {
        obs_source_t *current = obs_frontend_get_current_scene();
        if (current == obs_scene_get_source(guest)) mark("confirmed");
        obs_source_release(current);
    }
    if (e == OBS_FRONTEND_EVENT_SCRIPTING_SHUTDOWN) {
        stopFeeder();
        media_test::release();
        programGateFixture.release();
        renameDecoy = nullptr;
        if (tick) { tick->stop(); delete tick; tick = nullptr; }
        obs_source_release(mic); mic = nullptr;
        obs_scene_release(intro); intro = nullptr; obs_scene_release(guest); guest = nullptr;
    }
}
}
bool obs_module_load() {
    root = QDir::fromNativeSeparators(qEnvironmentVariable("DIRECTOR_REHEARSAL_ROOT"));
    if (root.isEmpty() || !QFile::exists(root + "/rehearsal.only") ||
        QDir::cleanPath(QCoreApplication::applicationDirPath()) != QDir::cleanPath(root + binSuffix)) return false;
    obs_source_info info{};
    info.id = fixtureKind;
#ifdef __APPLE__
    info.version = 9000;
#endif
    info.type = OBS_SOURCE_TYPE_INPUT; info.output_flags = OBS_SOURCE_AUDIO;
    info.get_name = [](void*){return "Synthetic rehearsal input";};
    info.create = [](obs_data_t *, obs_source_t *s) -> void* {return s;};
    info.destroy = [](void*) {};
    obs_register_source(&info);
    media_test::registerStateSource();
    obs_frontend_add_event_callback(event,nullptr);
    return true;
}
void obs_module_unload() { stopFeeder(); obs_frontend_remove_event_callback(event,nullptr); }
