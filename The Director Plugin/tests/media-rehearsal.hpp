// Only loaded by the rehearsal driver inside its isolated portable OBS.
#include <QComboBox>
#include <QElapsedTimer>
#include <QLabel>
#include <obs.hpp>
#include <atomic>

namespace media_test {
constexpr char storyName[] = "SETUP - Story 3";
constexpr char nextName[] = "02 Camera";
constexpr char shareName[] = "05 Share Full Screen";
constexpr char clipName[] = "Rehearsal Segment.mp4";
OBSSceneAutoRelease story, next, share, shared, placeholder;
OBSSourceAutoRelease clip, replacement;
QTimer *timer = nullptr;
std::atomic<obs_media_state> state{OBS_MEDIA_STATE_NONE};

void registerStateSource() {
    obs_source_info info{};
    info.id = "director_media_state_fixture"; info.type = OBS_SOURCE_TYPE_INPUT;
    info.output_flags = OBS_SOURCE_ASYNC_VIDEO | OBS_SOURCE_CONTROLLABLE_MEDIA;
    info.get_name = [](void *) { return "State-only fixture"; };
    info.create = [](obs_data_t *, obs_source_t *s) -> void * { return s; };
    info.destroy = [](void *) {};
    info.media_get_state = [](void *) { return state.load(); };
    obs_register_source(&info);
}
void release() {
    if (timer) { timer->stop(); delete timer; timer = nullptr; }
    clip = nullptr; replacement = nullptr; story = nullptr; next = nullptr; share = nullptr; shared = nullptr; placeholder = nullptr;
}
void run(QString root, QMainWindow *main, QDockWidget *dock) {
    const bool restored = QFile::exists(root + "/restored.only");
    const bool basic = QFile::exists(root + "/media-basic.only");
    const bool studio = QFile::exists(root + "/studio.only");
    const bool returnToPrevious = QFile::exists(root + "/return-previous.only");
    const bool fromCamera = QFile::exists(root + "/return-from-camera.only");
    const bool removePrevious = QFile::exists(root + "/remove-previous.only");
    constexpr char previousTarget[] = "Return to previous Program scene";
    if (restored) {
        story = obs_get_scene_by_name(storyName); next = obs_get_scene_by_name(nextName);
        share = obs_get_scene_by_name(shareName); shared = obs_get_scene_by_name("INPUT - Shared Screen");
        clip = obs_get_source_by_name(clipName); replacement = obs_get_source_by_name("Replacement media");
    } else {
        story = obs_scene_create(storyName); next = obs_scene_create(nextName); share = obs_scene_create(shareName);
        shared = obs_scene_create("INPUT - Shared Screen"); placeholder = obs_scene_create("Story placeholder");
        OBSDataAutoRelease settings = obs_data_create();
        obs_data_set_bool(settings, "is_local_file", true);
        obs_data_set_bool(settings, "restart_on_activate", true);
        obs_data_set_bool(settings, "looping", false);
        obs_data_set_string(settings, "local_file", (root + "/last-seconds.mp4").toUtf8());
        clip = obs_source_create("ffmpeg_source", clipName, settings, nullptr);
        replacement = obs_source_create("director_media_state_fixture", "Replacement media", nullptr, nullptr);
        if (!story || !next || !share || !shared || !placeholder || !clip || !replacement) return;
        obs_source_set_audio_mixers(clip, 0);
        obs_sceneitem_set_visible(obs_scene_add(story, obs_scene_get_source(placeholder)), false);
        obs_scene_add(story, clip);
        obs_sceneitem_set_visible(obs_scene_add(story, replacement), false);
        obs_sceneitem_set_visible(obs_scene_add(shared, obs_scene_get_source(story)), false);
        obs_scene_add(share, obs_scene_get_source(shared));
    }
    if (!story || !next || !share || !shared || !clip || !replacement) return;
    auto *clipItem = obs_scene_find_source(story, clipName);
    auto *replacementItem = obs_scene_find_source(story, "Replacement media");
    auto *nested = obs_scene_find_source(shared, storyName);
    if (!clipItem || !replacementItem || !nested) return;
    if (obs_frontend_preview_program_mode_active() != studio) obs_frontend_set_preview_program_mode(studio);
    obs_frontend_set_current_scene(obs_scene_get_source(fromCamera ? next.Get() : share.Get()));
    dock->show();
    auto *edit = dock->findChild<QPushButton *>("directorMediaSettings");
    auto *enable = dock->findChild<QPushButton *>("directorMediaEnable");
    auto *voice = dock->findChild<QPushButton *>("directorVoiceStart");
    auto *countdown = dock->findChild<QLabel *>("directorMediaCountdown");
    if (!edit || !enable || !voice || !countdown || enable->isChecked()) return;
    edit->click();
    auto *scenes = dock->findChild<QComboBox *>("directorMediaScene");
    auto *clips = dock->findChild<QComboBox *>("directorMediaSource");
    auto *dest = dock->findChild<QComboBox *>("directorMediaTarget");
    if (!scenes || !clips || !dest) return;
    scenes->setCurrentIndex(scenes->findText(storyName));
    if (scenes->currentText() != storyName || clips->findText(clipName) < 0 || !clips->currentData().toString().isEmpty()) return;
    const QString target = returnToPrevious ? previousTarget : nextName;
    if (restored && (!returnToPrevious || fromCamera) && dest->currentText() != target) {
        blog(LOG_ERROR, "[Media rehearsal] Lost the saved destination."); return;
    }
    dest->setCurrentIndex(dest->findText(target));
    dock->findChild<QPushButton *>("directorMediaSaveEnable")->click();
    if (edit->isChecked() || !enable->isChecked()) return;
    QElapsedTimer elapsed; elapsed.start();
    timer = new QTimer(main);
    QObject::connect(timer, &QTimer::timeout, main, [=, stage=0, reported=-1, settledSince=qint64(-1)]() mutable {
        OBSSourceAutoRelease current = obs_frontend_get_current_scene();
        bool atStory = current.Get() == obs_scene_get_source(story);
        bool atNext = current.Get() == obs_scene_get_source(next);
        bool atShare = current.Get() == obs_scene_get_source(share);
        bool atEntry = fromCamera ? atNext : atShare;
        bool atDestination = returnToPrevious ? atEntry : atNext;
        auto playback = obs_source_media_get_state(clip);
        if (reported != stage) { blog(LOG_INFO, "[Media rehearsal] Step %d, program %s.", stage, current ? obs_source_get_name(current) : "none"); reported = stage; }
        auto advance = [&] { ++stage; settledSince = -1; elapsed.restart(); };
        auto holdSettledProgram = [&] {
            OBSSourceAutoRelease transition = obs_get_output_source(0);
            OBSSourceAutoRelease output = transition ? obs_transition_get_source(transition, OBS_TRANSITION_SOURCE_A) : nullptr;
            OBSSourceAutoRelease destination = transition ? obs_transition_get_source(transition, OBS_TRANSITION_SOURCE_B) : nullptr;
            if (!current || !output || destination || obs_transition_is_active(transition) ||
                qstrcmp(obs_source_get_name(current), obs_source_get_name(output)) != 0) {
                settledSince = -1;
                return false;
            }
            if (settledSince == -1) settledSince = elapsed.elapsed();
            // Allow the native media confirmation timer to observe the actual output before detouring.
            return elapsed.elapsed() - settledSince >= 200;
        };
        auto hasCountdown = [&] {
            return !countdown->isHidden() && countdown->text().startsWith("Clip remaining 0:");
        };
        auto countdownCleared = [&] { return countdown->isHidden() && countdown->text().isEmpty(); };
        auto finish = [&] {
            timer->stop();
            QFile f(root + "/media-confirmed"); if (f.open(QIODevice::WriteOnly)) f.write("ok");
            QTimer::singleShot(300, main, &QWidget::close);
        };
        if (voice->text() != "Start Director") { timer->stop(); return; }
        switch (stage) {
        case 0:
            if (atEntry && elapsed.elapsed() > 600 && !obs_source_active(clip)) {
                if (studio) {
                    obs_frontend_set_current_preview_scene(obs_scene_get_source(story)); stage = 14; elapsed.restart();
                } else {
                    obs_frontend_set_current_scene(obs_scene_get_source(story)); advance();
                }
            }
            break;
        case 1:
            if (atStory && playback == OBS_MEDIA_STATE_PLAYING && elapsed.elapsed() > 550) {
                if (!hasCountdown()) { timer->stop(); return; }
                if (removePrevious) {
                    obs_source_remove(obs_scene_get_source(share));
                    stage = 15; elapsed.restart(); break;
                }
                if (restored || basic) { stage = 4; elapsed.restart(); break; }
                obs_source_media_play_pause(clip, true); stage = 16; elapsed.restart();
            }
            break;
        case 2:
            if (!atStory) { timer->stop(); return; }
            if (playback == OBS_MEDIA_STATE_STOPPED && elapsed.elapsed() > 650) {
                if (!countdownCleared()) { timer->stop(); return; }
                obs_frontend_set_current_scene(obs_scene_get_source(share)); advance();
            }
            break;
        case 3:
            if (atShare && !obs_source_active(clip) && elapsed.elapsed() > 600) {
                // Normal operator entry. OBS starts the clip automatically.
                obs_frontend_set_current_scene(obs_scene_get_source(story)); advance();
            }
            break;
        case 4:
            if (atDestination && holdSettledProgram()) {
                if (!countdownCleared()) { timer->stop(); return; }
                if (restored || basic) { finish(); break; }
                obs_frontend_set_current_scene(obs_scene_get_source(share));
                advance();
            }
            break;
        case 5:
            if (atShare && !obs_source_active(clip) && elapsed.elapsed() > 600) {
                // The same story is now visibly nested in a different program scene.
                obs_sceneitem_set_visible(nested, true); advance();
            }
            break;
        case 6:
            if (!atShare) { timer->stop(); return; }
            if (playback == OBS_MEDIA_STATE_PLAYING) advance();
            break;
        case 7:
            if (!atShare) { timer->stop(); return; }
            if (playback == OBS_MEDIA_STATE_ENDED) advance();
            break;
        case 8:
            if (!atShare) { timer->stop(); return; }
            if (elapsed.elapsed() > 550) {
                obs_sceneitem_set_visible(nested, false);
                obs_sceneitem_set_visible(replacementItem, true);
                state = OBS_MEDIA_STATE_PLAYING;
                obs_frontend_set_current_scene(obs_scene_get_source(story)); advance();
            }
            break;
        case 9:
            if (atStory && elapsed.elapsed() > 600) {
                if (!countdownCleared()) { timer->stop(); return; }
                state = OBS_MEDIA_STATE_ENDED; advance();
            }
            break;
        case 10:
            if (!atStory) { timer->stop(); return; }
            if (elapsed.elapsed() > 650) {
                obs_sceneitem_set_visible(clipItem, false); advance();
            }
            break;
        case 11:
            if (!atStory) { timer->stop(); return; }
            // Enabling a clip which already ended must wait for a fresh playback.
            if (elapsed.elapsed() > 500) { state = OBS_MEDIA_STATE_PLAYING; advance(); }
            break;
        case 12:
            if (elapsed.elapsed() > 550) {
                if (!countdownCleared()) { timer->stop(); return; }
                state = OBS_MEDIA_STATE_ENDED; advance();
            }
            break;
        case 13:
            if (atNext && holdSettledProgram()) {
                obs_frontend_set_current_scene(obs_scene_get_source(share));
                obs_sceneitem_set_visible(replacementItem, false); obs_sceneitem_set_visible(clipItem, true);
                finish();
            }
            break;
        case 14: {
            OBSSourceAutoRelease preview = obs_frontend_get_current_preview_scene();
            if (!atEntry) { timer->stop(); return; }
            if (preview.Get() == obs_scene_get_source(story) && elapsed.elapsed() > 650) {
                if (!countdownCleared()) { timer->stop(); return; }
                blog(LOG_INFO, "[Media rehearsal] Preview held Program; transitioning the dedicated media scene to Program.");
                obs_frontend_preview_program_trigger_transition(); stage = 1; elapsed.restart();
            }
            break;
        }
        case 15:
            if (!atStory) { timer->stop(); return; }
            if (playback == OBS_MEDIA_STATE_ENDED && elapsed.elapsed() > 3000) finish();
            break;
        case 16:
            if (!atStory) { timer->stop(); return; }
            if (playback == OBS_MEDIA_STATE_PAUSED && elapsed.elapsed() > 350) {
                if (!countdownCleared()) { timer->stop(); return; }
                obs_source_media_play_pause(clip, false); stage = 17; elapsed.restart();
            }
            break;
        case 17:
            if (!atStory) { timer->stop(); return; }
            if (playback == OBS_MEDIA_STATE_PLAYING && elapsed.elapsed() > 350) {
                if (!hasCountdown()) { timer->stop(); return; }
                obs_source_media_stop(clip); stage = 2; elapsed.restart();
            }
            break;
        }
    });
    timer->start(50);
}
}
