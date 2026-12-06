#include <obs-module.h>
#include <obs-frontend-api.h>
#include <util/config-file.h>
#include <browser-panel.hpp>
#include <QComboBox>
#include <QCoreApplication>
#include "media-rules.hpp"
#include <QDateTime>
#include <QDir>
#include <QFileInfo>
#include <QHBoxLayout>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLabel>
#include <QLockFile>
#include <QPointer>
#include <QProcess>
#include <algorithm>
#include <QPushButton>
#include <QTimer>
#include <QThread>
#ifdef __APPLE__
#include <fcntl.h>
#include <unistd.h>
#endif
#include <QUuid>
#include <QVBoxLayout>
#include <atomic>
#include <memory>
#include <utility>

OBS_DECLARE_MODULE()
MODULE_EXPORT const char *obs_module_description() { return "Switch OBS scenes with local voice cues and media playback events"; }
MODULE_EXPORT const char *obs_module_name() { return "The Director"; }

// The existing PCM transport runs on the audio thread; the UI thread owns source references.
extern "C" {
int director_request(const char *, char *, uint32_t *);
#ifdef __APPLE__
int director_session_start();
void director_session_parent_started();
void director_session_end();
#else
int director_worker_connected(uint32_t);
#endif
int director_alive();
void director_format(uint32_t, uint32_t, uint32_t, bool (*)(const void *));
void director_audio(void *, void *, const audio_data *, bool);
void director_error(uint32_t);
void director_close();
}

namespace {
constexpr char dockId[] = "the-director.controls";

bool isMic(obs_source_t *s)
{
#ifdef __APPLE__
    constexpr char kind[] = "coreaudio_input_capture";
#else
    constexpr char kind[] = "wasapi_input_capture";
#endif
    return s && qstrcmp(obs_source_get_unversioned_id(s), kind) == 0 && !obs_source_removed(s);
}

bool addInput(void *data, obs_source_t *s)
{
    if (isMic(s)) {
        obs_data_t *settings = obs_source_get_settings(s);
        static_cast<QJsonArray *>(data)->append(QJsonObject{
            {"uuid", obs_source_get_uuid(s)}, {"name", obs_source_get_name(s)},
            {"kind", obs_source_get_unversioned_id(s)}, {"active", obs_source_active(s)},
            {"muted", obs_source_muted(s)}, {"device_id", obs_data_get_string(settings, "device_id")}});
        obs_data_release(settings);
    }
    return true;
}

class SourceAudio {
    obs_source_t *source = nullptr;
    bool attached = false;
    obs_audio_info format{};
    QByteArray selected;
    int selectedChannel = -1;

    static void capture(void *param, obs_source_t *s, const audio_data *data, bool muted)
    {
        director_audio(param, s, data, muted);
    }

    void detach()
    {
        if (attached)
            obs_source_remove_audio_capture_callback(source, capture, nullptr);
        attached = false;
        obs_source_release(source);
        source = nullptr;
    }

public:
    QByteArray pipe;
    void close() { detach(); director_close(); }
    void select(QByteArray uuid, int channel)
    {
        if (uuid == selected && channel == selectedChannel) return;
        close();
        selected = uuid;
        selectedChannel = channel;
    }
    void poll(uint32_t workerPid)
    {
        if (selected.isEmpty()) return;
        obs_audio_info info{};
        if (source) {
            if (!director_alive()) {
                close();
            } else if (attached && (!isMic(source) || !obs_source_active(source) || !obs_get_audio_info(&info)
                                    || info.samples_per_sec != format.samples_per_sec || info.speakers != format.speakers)) {
                detach();
                director_error(3);
                director_close();
            }
            return;
        }
        char uuid[37]{};
        uint32_t channel = 0;
        if (!director_request(pipe.constData(), uuid, &channel))
            return;
#ifdef __APPLE__
        // Only the child we launched inherits the peer endpoint.
        (void)workerPid;
#else
        if (!director_worker_connected(workerPid)) { director_close(); return; }
#endif
        if (selected != uuid || selectedChannel != int(channel)) {
            director_close();
            return;
        }
        source = obs_get_source_by_uuid(uuid);
        if (!isMic(source) || !obs_source_active(source) || !obs_get_audio_info(&format)) {
            director_error(3);
            if (!source) director_close();
            return;
        }
        auto channels = static_cast<uint32_t>(get_audio_channels(format.speakers));
        if (channel >= channels) { director_error(2); return; }
        director_format(format.samples_per_sec, channels, channel,
                        [](const void *p) { return obs_source_active(static_cast<const obs_source_t *>(p)); });
        obs_source_add_audio_capture_callback(source, capture, nullptr);
        attached = true;
    }
};

class DirectorDock final : public QWidget {
    static constexpr char breakHotkeyName[] = "TheDirector.TakeBreak";
    QVBoxLayout *layout;
    QLabel *message;
    QPushButton *button;
    QComboBox *breakScenes;
    QPushButton *takeBreak;
    QLabel *breakStatus;
    QByteArray breakSceneId;
    obs_hotkey_id breakHotkey = OBS_INVALID_HOTKEY_ID;
    std::atomic_uint64_t breakHotkeyGeneration{0};
    QProcess process;
    QTimer timer;
    SourceAudio audio;
    std::unique_ptr<QLockFile> profileLock;
    std::unique_ptr<QCef> cef;
    QCefWidget *browser = nullptr;
    QString profile, errorText;
    QByteArray received;
    QJsonObject last;
    int revision = 0, ticks = 0, port = 0;
    QString dockSession;
    bool ready = false, changing = false, stopping = false;
    bool emergencyActive = false;
    QString pendingEmergencyAck;
    OBSDataArrayAutoRelease legacyRundown;

    void takeConfiguredBreak()
    {
        if (changing || breakSceneId.isEmpty()) return;
        obs_frontend_source_list scenes{};
        obs_frontend_get_scenes(&scenes);
        obs_source_t *target = nullptr;
        for (size_t i = 0; i < scenes.sources.num; ++i) {
            auto *scene = scenes.sources.array[i];
            if (!obs_source_removed(scene) && breakSceneId == obs_source_get_uuid(scene)) {
                target = scene;
                break;
            }
        }
        const bool found = target != nullptr;
        if (found) {
            stop();
            obs_frontend_set_current_scene(target);
        }
        obs_frontend_source_list_free(&scenes);
        refreshBreakScenes();
        breakStatus->setText(found ? "Automation paused. Return in OBS, then re-enable voice and media as needed."
                                   : "Break scene unavailable. Choose an existing OBS scene.");
        breakStatus->show();
    }

    void send(const QJsonObject &msg)
    {
        if (process.state() == QProcess::Running)
            process.write(QJsonDocument(msg).toJson(QJsonDocument::Compact) + '\n');
    }
    void clearBrowser()
    {
        if (auto *old = std::exchange(browser, nullptr)) {
            old->closeBrowser();
            delete old;
        }
    }
    void reset()
    {
        emergencyActive = false;
        pendingEmergencyAck.clear();
        mediaRules->pause();
        mediaRules->setEmergency(false);
        ready = false;
        port = 0;
        dockSession.clear();
        timer.stop();
        audio.close();
        audio.select({}, -1);
        clearBrowser();
        profileLock.reset();
#ifdef __APPLE__
        director_session_end();
#endif
        button->setText("Start Director");
        button->setEnabled(true);
        message->setText(errorText.isEmpty() ? (stopping ? "Director stopped." : "Speech engine exited. Switching is paused.") : errorText);
        message->show();
        stopping = false;
    }
    void confirmEmergencyWhenSettled(const QString &id)
    {
        if (!ready || stopping || !emergencyActive || pendingEmergencyAck != id) return;
        if (!changing && director_program::observe().settled()) {
            pendingEmergencyAck.clear();
            send({{"type", "emergency_ack"}, {"id", id}});
        } else {
            QTimer::singleShot(50, this, [this, id] { confirmEmergencyWhenSettled(id); });
        }
    }
    void openPage()
    {
        if (browser || !port || dockSession.isEmpty() || !cef->initialized()) return;
        browser = cef->create_widget(this, QString("http://127.0.0.1:%1/#session=%2").arg(port).arg(dockSession).toStdString());
        if (!browser) { stop("OBS could not open its browser panel."); return; }
        browser->allowAllPopups(false);
        layout->addWidget(browser, 1);
        message->hide();
        blog(LOG_INFO, "[The Director] Local dock connected on 127.0.0.1:%d. Worker PID %lld.",
             port, static_cast<long long>(process.processId()));
    }
    void start()
    {
        if (!cef) {
            if (obs_browser_qcef_version() == 3) cef.reset(obs_browser_init_panel());
            if (!cef) { message->setText("Enable the OBS Browser component and reopen OBS."); return; }
        }
        cef->init_browser();
#ifdef __APPLE__
        BPtr<char> data = obs_module_file("engine/Director Voice.app/Contents/MacOS/director-engine");
#else
        BPtr<char> data = obs_module_file("engine/director-engine.exe");
#endif
        BPtr<char> cfg = obs_module_config_path("");
        const QString exe = QFileInfo(QString::fromUtf8(data.Get())).absoluteFilePath();
        const QString configPath = QString::fromUtf8(cfg.Get());
        profile = QDir(configPath).absolutePath();
        if (!QFileInfo(exe).isFile() || configPath.isEmpty() || !QDir().mkpath(profile)) {
            message->setText("Check the complete plugin installation and writable OBS settings folder."); return;
        }
        profileLock = std::make_unique<QLockFile>(QDir(profile).filePath("engine.lock"));
        if (!profileLock->tryLock()) {
            profileLock.reset(); message->setText("Another OBS instance is using this Director profile."); return;
        }
#ifdef __APPLE__
        const int peer = director_session_start();
        if (peer < 0) {
            profileLock.reset(); message->setText("Could not open the private audio session."); return;
        }
        audio.pipe = QByteArray::number(peer);
        process.setChildProcessModifier([peer] {
            if (fcntl(peer, F_SETFD, 0) < 0) _exit(126);
        });
#else
        audio.pipe = R"(\\.\pipe\TheDirector-)" + QUuid::createUuid().toByteArray(QUuid::WithoutBraces);
#endif
        last = {}; received.clear(); errorText.clear(); stopping = false; ticks = 0;
        process.setWorkingDirectory(QFileInfo(exe).absolutePath());
        process.setProgram(exe);
        message->setText("Starting local speech engine…");
        button->setText("Stop Director");
        process.start();
    }
    void switchScene(const QJsonObject &m)
    {
        // Revalidate the intent on the OBS UI thread, including any manual change since recognition.
        const auto program = director_program::observe();
        const qint64 age = QDateTime::currentMSecsSinceEpoch() - m["issued"].toInteger();
        const bool settled = program.canTake();
        bool allowed = ready && !stopping && !changing && !emergencyActive && age >= 0 && age < 1500
                       && settled && revision == m["revision"].toInt(-1)
                       && m["from"].toString() == QString::fromUtf8(obs_source_get_name(program.scene));
        const auto fromId = m["fromUuid"].toString();
        if (allowed && !fromId.isEmpty())
            allowed = fromId == QString::fromUtf8(obs_source_get_uuid(program.scene));
        if (allowed) {
            BPtr<char> collectionName = obs_frontend_get_current_scene_collection();
            allowed = last["collectionName"].toString() == QString::fromUtf8(collectionName.Get());
        }
        const auto name = m["scene"].toString();
        const auto id = m["sceneUuid"].toString();
        obs_source_t *target = nullptr;
        if (allowed) {
            const auto scenes = last["scenes"].toArray();
            for (const auto &row : scenes) {
                const auto scene = row.toObject();
                const bool matches = id.isEmpty() ? scene["sceneName"].toString() == name
                                                  : scene["sceneUuid"].toString() == id;
                if (!matches) continue;
                const auto targetId = scene["sceneUuid"].toString().toUtf8();
                if (!targetId.isEmpty()) target = obs_get_source_by_uuid(targetId.constData());
                break;
            }
        }
        allowed = target && !obs_source_removed(target) && obs_scene_from_source(target) &&
                  !obs_source_is_group(target);
        const auto duration = allowed ? director_program::configuredDuration(target) : 0;
        if (allowed) obs_frontend_set_current_scene(target);
        obs_source_release(target);
        const char *reason = allowed ? "" : settled ? "Scene or controller state changed" : "Program transition is still in progress";
        send({{"type","result"},{"id",m["id"]},{"ok",allowed},{"reason",reason},
              {"transition_duration_ms", static_cast<qint64>(duration)}});
    }
    void read()
    {
        received += process.readAllStandardOutput();
        if (received.size() > 262144) { stop("Unexpected speech engine output."); return; }
        qsizetype end;
        while ((end = received.indexOf('\n')) >= 0) {
            auto m = QJsonDocument::fromJson(received.left(end)).object();
            received.remove(0, end + 1);
            if (stopping) continue;
            if (m["type"] == "ready" && !ready && m["protocol"].toInt() == 2) {
                port = m["port"].toInt();
                dockSession = m["session"].toString();
                const auto tokenChar = [](QChar ch) {
                    return (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
                           (ch >= '0' && ch <= '9') || ch == '-' || ch == '_';
                };
                if (port < 1 || port > 65535 || dockSession.size() != 43 ||
                    !std::all_of(dockSession.cbegin(), dockSession.cend(), tokenChar)) {
                    stop("Invalid local dock session."); return;
                }
                ready = true;
                snapshot();
                openPage();
            } else if (m["type"] == "emergency") {
                emergencyActive = m["active"].toBool();
                mediaRules->setEmergency(emergencyActive);
                pendingEmergencyAck = emergencyActive ? m["id"].toString() : QString();
                if (!pendingEmergencyAck.isEmpty()) confirmEmergencyWhenSettled(QString(pendingEmergencyAck));
            } else if (m["type"] == "source") {
                audio.select(m["uuid"].toString().toUtf8(), m["channel"].toInt(-1));
            } else if (m["type"] == "switch") {
                switchScene(m);
            }
        }
    }

public:
    MediaRules *mediaRules;
    DirectorDock()
    {
        layout = new QVBoxLayout(this);
        layout->setContentsMargins(4,4,4,4);
        button = new QPushButton("Start Director", this);
        button->setObjectName("directorVoiceStart");
        message = new QLabel("Start to configure your microphone and scene cues.", this);
        message->setWordWrap(true);
        breakScenes = new QComboBox(this);
        breakScenes->setObjectName("directorBreakScene");
        breakScenes->setAccessibleName("Break scene");
        breakScenes->setToolTip("Choose a scene for breaks in this collection. Select Choose break scene to clear it.");
        breakScenes->setSizeAdjustPolicy(QComboBox::AdjustToMinimumContentsLengthWithIcon);
        takeBreak = new QPushButton("Take break", this);
        takeBreak->setObjectName("directorTakeBreak");
        takeBreak->setToolTip("Stops voice and pauses media switching, then takes your configured break scene.");
        breakStatus = new QLabel(this);
        breakStatus->setObjectName("directorBreakStatus");
        breakStatus->setWordWrap(true);
        breakStatus->hide();
        auto *breakRow = new QHBoxLayout;
        breakRow->addWidget(breakScenes, 1);
        breakRow->addWidget(takeBreak);
        mediaRules = new MediaRules(this, [this](const director_program::Observation &program) {
            publishSnapshot(program);
        });
        layout->addWidget(button); layout->addLayout(breakRow); layout->addWidget(breakStatus);
        layout->addWidget(mediaRules); layout->addWidget(message);
        connect(breakScenes, &QComboBox::activated, this, [this](int index) {
            if (changing) return;
            breakSceneId = breakScenes->itemData(index).toByteArray();
            ++breakHotkeyGeneration;
            refreshBreakScenes();
            breakStatus->hide();
            obs_frontend_save();
        });
        connect(takeBreak, &QPushButton::clicked, this, [this] { takeConfiguredBreak(); });
        refreshBreakScenes();
        connect(button, &QPushButton::clicked, this, [this] {
            if (process.state() == QProcess::NotRunning) start(); else stop();
        });
        connect(&process, &QProcess::started, this, [this] {
#ifdef __APPLE__
            director_session_parent_started();
#endif
            if (stopping) { process.kill(); return; }
            send({{"type","init"},{"protocol",2},{"profile",profile},{"obsBin",QCoreApplication::applicationDirPath()},
                  {"pipe",QString::fromUtf8(audio.pipe)}});
            timer.start(50);
        });
        connect(&process, &QProcess::readyReadStandardOutput, this, [this]{ read(); });
        connect(&process, &QProcess::readyReadStandardError, this, [this] {
            const auto text = process.readAllStandardError().trimmed();
            if (!text.isEmpty()) {
                blog(LOG_INFO, "[The Director engine] %s", text.constData());
                if (text.startsWith("Director engine:")) errorText = QString::fromUtf8(text.left(300));
            }
        });
        connect(&process, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
            if (error == QProcess::FailedToStart) { errorText = process.errorString(); reset(); }
        });
        connect(&process, &QProcess::finished, this, [this] { reset(); });
        connect(&timer, &QTimer::timeout, this, [this] {
            if (stopping) return;
            ++ticks;
            if (!browser && ticks > 600) { stop("The local dock did not finish starting. Check the OBS log and retry."); return; }
            if (!ready) return;
            audio.poll(static_cast<uint32_t>(process.processId()));
            if (ticks % 10 == 0) { snapshot(); openPage(); }
        });
    }
    void snapshot()
    {
        if (!ready || changing || stopping) return;
        const auto program = director_program::observe();
        mediaRules->observeProgram(program);
        publishSnapshot(program);
    }
    void publishSnapshot(const director_program::Observation &program)
    {
        if (!ready || changing || stopping || !program.settled()) return;
        QJsonArray scenes, inputs;
        obs_frontend_source_list list{};
        obs_frontend_get_scenes(&list);
        for (size_t i = 0; i < list.sources.num; ++i) {
            auto *scene = list.sources.array[i];
            if (obs_source_removed(scene)) continue;
            scenes.append(QJsonObject{{"sceneName", QString::fromUtf8(obs_source_get_name(scene))},
                                      {"sceneUuid", QString::fromUtf8(obs_source_get_uuid(scene))}});
        }
        obs_frontend_source_list_free(&list);
        obs_enum_sources(addInput, &inputs);
        const auto current = QString::fromUtf8(obs_source_get_name(program.scene));
        const auto currentId = QString::fromUtf8(obs_source_get_uuid(program.scene));
        BPtr<char> collectionName = obs_frontend_get_current_scene_collection();
        QJsonObject data{{"type","snapshot"},{"scenes",scenes},{"current",current},{"currentUuid",currentId},
                         {"collectionName",QString::fromUtf8(collectionName.Get())},{"inputs",inputs}};
        if (last == data) return;
        const bool mediaChange = last["currentUuid"].toString() != currentId && mediaRules->takeMediaProgramOrigin(program.scene);
        last = data;
        if (mediaChange) data["origin"] = "media";
        data["revision"] = ++revision;
        send(data);
    }
    void collection(bool transitioning)
    {
        ++breakHotkeyGeneration;
        changing = transitioning;
        breakStatus->hide();
        refreshBreakScenes();
        last = {};
        if (changing && ready) send({{"type","snapshot"},{"revision",++revision},{"changing",true}});
        else snapshot();
    }
    void refreshBreakScenes()
    {
        breakScenes->setEnabled(!changing);
        if (changing) { takeBreak->setEnabled(false); return; }
        breakScenes->clear();
        breakScenes->addItem("Choose break scene", QByteArray{});
        obs_frontend_source_list scenes{};
        obs_frontend_get_scenes(&scenes);
        int selection = 0;
        for (size_t i = 0; i < scenes.sources.num; ++i) {
            auto *scene = scenes.sources.array[i];
            if (obs_source_removed(scene)) continue;
            const QByteArray id = obs_source_get_uuid(scene);
            if (id.isEmpty()) continue;
            breakScenes->addItem(QString::fromUtf8(obs_source_get_name(scene)), id);
            if (id == breakSceneId) selection = breakScenes->count() - 1;
        }
        obs_frontend_source_list_free(&scenes);
        takeBreak->setEnabled(selection != 0);
        if (!selection && !breakSceneId.isEmpty()) {
            breakScenes->addItem("Break scene unavailable", breakSceneId);
            selection = breakScenes->count() - 1;
        }
        breakScenes->setCurrentIndex(selection);
    }
    void persistBreak(obs_data_t *data, bool saving)
    {
        constexpr char key[] = "the-director-break-scene";
        if (saving) {
            if (breakSceneId.isEmpty()) obs_data_erase(data, key);
            else obs_data_set_string(data, key, breakSceneId.constData());
        } else {
            ++breakHotkeyGeneration;
            breakSceneId = obs_data_get_string(data, key);
            refreshBreakScenes();
        }
    }
    void preserveLegacyCollectionData(obs_data_t *data, bool saving)
    {
        // Pass through the original array so saving in OBS preserves data for older versions.
        constexpr char key[] = "the-director-show-rundown";
        if (!saving) legacyRundown = obs_data_get_array(data, key);
        else if (legacyRundown) obs_data_set_array(data, key, legacyRundown);
    }
    void registerBreakHotkey()
    {
        breakHotkey = obs_hotkey_register_frontend(
            breakHotkeyName, "The Director: Take break",
            [](void *data, obs_hotkey_id id, obs_hotkey_t *, bool pressed) {
                if (!pressed) return;
                auto *self = static_cast<DirectorDock *>(data);
                const auto generation = self->breakHotkeyGeneration.load();
                QMetaObject::invokeMethod(self, [self, id, generation] {
                    if (id == self->breakHotkey && generation == self->breakHotkeyGeneration &&
                        self->takeBreak->isEnabled())
                        self->takeConfiguredBreak();
                }, Qt::QueuedConnection);
            }, this);
    }
    void loadBreakHotkey()
    {
        ++breakHotkeyGeneration;
        if (breakHotkey == OBS_INVALID_HOTKEY_ID) return;
        auto *config = obs_frontend_get_profile_config();
        const char *json = config ? config_get_string(config, "Hotkeys", breakHotkeyName) : nullptr;
        OBSDataAutoRelease data = json ? obs_data_create_from_json(json) : nullptr;
        OBSDataArrayAutoRelease bindings = data ? obs_data_get_array(data, "bindings") : nullptr;
        obs_hotkey_load(breakHotkey, bindings);
    }
    void stop(const QString &error = {})
    {
        mediaRules->pause();
        if (process.state() == QProcess::NotRunning || stopping) return;
        stopping = true; ready = false; errorText = error;
        timer.stop(); audio.close(); clearBrowser();
        button->setEnabled(false); message->show(); message->setText("Stopping Director…");
        send({{"type","stop"}});
        process.closeWriteChannel();
        auto pid = process.processId();
        QTimer::singleShot(2500, this, [this,pid] {
            if (stopping && process.processId() == pid) process.kill();
        });
    }
    void shutdown()
    {
        if (breakHotkey != OBS_INVALID_HOTKEY_ID) {
            obs_hotkey_unregister(breakHotkey);
            breakHotkey = OBS_INVALID_HOTKEY_ID;
        }
        stop();
        if (process.state() != QProcess::NotRunning && !process.waitForFinished(900)) {
            process.kill(); process.waitForFinished(600);
        }
    }
    ~DirectorDock() override { shutdown(); }
};

QPointer<DirectorDock> dock;
void saveSettings(obs_data_t *data, bool saving, void *) {
    if (!dock) return;
    dock->mediaRules->persist(data, saving);
    dock->preserveLegacyCollectionData(data, saving);
    dock->persistBreak(data, saving);
}
void onEvent(obs_frontend_event event, void *)
{
    if (!dock) return;
    if (QThread::currentThread() != dock->thread()) {
        QMetaObject::invokeMethod(dock, [event] { onEvent(event, nullptr); }, Qt::QueuedConnection);
        return;
    }
    switch (event) {
    case OBS_FRONTEND_EVENT_SCENE_COLLECTION_CHANGING:
    case OBS_FRONTEND_EVENT_SCENE_COLLECTION_CHANGED: {
        const bool changing = event == OBS_FRONTEND_EVENT_SCENE_COLLECTION_CHANGING;
        dock->mediaRules->collection(changing);
        dock->collection(changing);
        break;
    }
    case OBS_FRONTEND_EVENT_FINISHED_LOADING:
        dock->mediaRules->bind();
        dock->refreshBreakScenes();
        dock->loadBreakHotkey();
        break;
    case OBS_FRONTEND_EVENT_PROFILE_CHANGED: dock->loadBreakHotkey(); break;
    case OBS_FRONTEND_EVENT_SCENE_CHANGED:
        dock->mediaRules->bind();
        dock->snapshot();
        break;
    case OBS_FRONTEND_EVENT_SCENE_LIST_CHANGED:
        dock->refreshBreakScenes();
        dock->snapshot();
        break;
    case OBS_FRONTEND_EVENT_SCENE_COLLECTION_RENAMED:
        dock->snapshot();
        break;
    case OBS_FRONTEND_EVENT_SCRIPTING_SHUTDOWN:
    case OBS_FRONTEND_EVENT_EXIT: dock->shutdown(); break;
    default: break;
    }
}
}

bool obs_module_load()
{
    dock = new DirectorDock;
    if (!obs_frontend_add_dock_by_id(dockId, "The Director", dock)) {
        delete dock.data(); return false;
    }
    obs_frontend_add_event_callback(onEvent, nullptr);
    obs_frontend_add_save_callback(saveSettings, nullptr);
    dock->registerBreakHotkey();
    blog(LOG_INFO, "[The Director] Registered native dock. Speech engine starts on request.");
    return true;
}

void obs_module_unload()
{
    obs_frontend_remove_event_callback(onEvent, nullptr);
    obs_frontend_remove_save_callback(saveSettings, nullptr);
    if (dock) {
        dock->shutdown();
        obs_frontend_remove_dock(dockId);
        delete dock.data();
    }
}
