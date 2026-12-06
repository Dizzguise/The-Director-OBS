#pragma once
#include <obs.hpp>
#include <obs-frontend-api.h>
#include "program-output.hpp"
#include <QComboBox>
#include <QElapsedTimer>
#include <QFormLayout>
#include <QLabel>
#include <QMap>
#include <QPushButton>
#include <QSet>
#include <QSignalBlocker>
#include <QTimer>
#include <QVBoxLayout>
#include <algorithm>
#include <functional>
#include <memory>
#include <utility>
#include <vector>

class MediaRules final : public QWidget {
    // The empty scene UUID retains the collection-wide meaning of 0.2.0 rules.
    using Key = QPair<QString, QString>; // program scene UUID, clip UUID
    using Names = QMap<QString, QString>; // UUID to display name
    struct Rule {
        QString sceneName, sourceName, target, targetName;
        bool returnToPrevious = false;
    };
    // The combo's action entry has no UUID. The persisted action is a separate flag.
    static constexpr int returnTargetIndex = 0;
    struct Watch {
        MediaRules *owner;
        int generation;
        QString id;
        Rule rule;
        OBSSignal ended;
        bool followsScene = false, playing = false, handled = false, deferredEnd = false;
    };
    QMap<Key, Rule> rules;
    std::vector<std::unique_ptr<Watch>> watches;
    QPushButton *settings, *arm, *save, *saveEnable, *remove;
    QWidget *editor;
    QComboBox *origins, *sources, *targets;
    QLabel *status, *countdown;
    QTimer clock;
    const std::function<void(const director_program::Observation &)> publishProgram;
    QString origin, autoClip, pendingOrigin, pendingTarget, pendingName;
    QString programScene, previousProgramScene, mediaProgramScene;
    QElapsedTimer pendingTime;
    qint64 pendingTimeout = 3500;
    int generation = 0, autoCount = -1;
    bool emergency = false, collectionChanging = false;

    static QString id(obs_source_t *s) { return s ? QString::fromUtf8(obs_source_get_uuid(s)) : QString(); }
    static QString name(obs_source_t *s) { return s ? QString::fromUtf8(obs_source_get_name(s)) : QString(); }
    static bool media(obs_source_t *s) {
        return s && !obs_source_removed(s) && (obs_source_get_output_flags(s) & OBS_SOURCE_CONTROLLABLE_MEDIA);
    }
    struct Walk {
        bool visibleOnly;
        Names clips;
        QSet<obs_scene_t *> visited;
        void visit(obs_source_t *source) {
            obs_scene_t *scene = source ? obs_group_or_scene_from_source(source) : nullptr;
            if (!scene || visited.contains(scene)) return;
            visited.insert(scene);
            obs_scene_enum_items(scene, [](obs_scene_t *, obs_sceneitem_t *item, void *data) {
                auto &walk = *static_cast<Walk *>(data);
                if (walk.visibleOnly && !obs_sceneitem_visible(item)) return true;
                auto *child = obs_sceneitem_get_source(item);
                if (media(child)) walk.clips.insert(id(child), name(child));
                else walk.visit(child);
                return true;
            }, this);
        }
    };
    static Names clipsIn(obs_source_t *scene, bool visibleOnly) {
        Walk walk{visibleOnly}; walk.visit(scene); return walk.clips;
    }
    static void fill(QComboBox *box, const Names &items, const QString &previous) {
        box->clear();
        for (auto i = items.cbegin(); i != items.cend(); ++i) box->addItem(i.value(), i.key());
        if (auto index = box->findData(previous); index >= 0) box->setCurrentIndex(index);
    }
    Key selection() const { return {origins->currentData().toString(), sources->currentData().toString()}; }
    bool returning() const { return targets->currentIndex() == returnTargetIndex; }
    void notice(const QString &text) {
        status->setText(text); status->setVisible(!text.isEmpty());
        if (!text.isEmpty()) blog(LOG_INFO, "[The Director media] %s", text.toUtf8().constData());
    }
    void showCountdown(const QString &text = {}) {
        if (countdown->text() == text) return;
        countdown->setText(text);
        countdown->setVisible(!text.isEmpty());
    }
    static QString remainingTime(obs_source_t *source) {
        const auto duration = obs_source_media_get_duration(source);
        const auto position = obs_source_media_get_time(source);
        if (position < 0 || duration <= position) return {};
        const auto seconds = (duration - position - 1) / 1000 + 1;
        return QString("Clip remaining %1:%2").arg(seconds / 60).arg(seconds % 60, 2, 10, QChar('0'));
    }
    void buttons() {
        settings->setText(QString("Media rules (%1)").arg(rules.size()));
        arm->setEnabled(!rules.isEmpty() && !emergency);
        arm->setText(arm->isChecked() ? "Disable media" : "Enable media");
        const Key key = selection();
        const QString dest = targets->currentData().toString();
        bool valid = sources->currentIndex() >= 0 && (!key.first.isEmpty() || !key.second.isEmpty())
                     && (returning() || (!dest.isEmpty() && dest != key.first));
        save->setEnabled(valid); saveEnable->setEnabled(valid && !emergency);
        remove->setEnabled(rules.contains(key));
    }
    void chooseClip() {
        const Key key = selection();
        auto rule = rules.constFind(key);
        if (rule == rules.cend()) {
            QString clip = key.second;
            if (clip.isEmpty()) {
                OBSSourceAutoRelease scene = obs_get_source_by_uuid(key.first.toUtf8());
                const Names visible = clipsIn(scene, true);
                if (visible.size() == 1) clip = visible.firstKey();
            }
            rule = rules.constFind({QString(), clip});
        }
        int target = -1;
        if (rule != rules.cend())
            target = rule->returnToPrevious ? returnTargetIndex : targets->findData(rule->target);
        targets->setCurrentIndex(target);
        buttons();
    }
    void chooseOrigin() {
        QString sceneId = origins->currentData().toString();
        OBSSourceAutoRelease scene = obs_get_source_by_uuid(sceneId.toUtf8());
        Names clips = clipsIn(scene, false);
        for (auto it = rules.cbegin(); it != rules.cend(); ++it) {
            if (it.key().first != sceneId || it.key().second.isEmpty() || clips.contains(it.key().second)) continue;
            OBSSourceAutoRelease src = obs_get_source_by_uuid(it.key().second.toUtf8());
            clips.insert(it.key().second, sceneId.isEmpty() && media(src)
                         ? name(src) : it->sourceName + " (unavailable)");
        }
        const QSignalBlocker blocker(sources);
        fill(sources, clips, {});
        if (!sceneId.isEmpty()) {
            sources->insertItem(0, "Follow the scene’s only visible clip", QString());
            sources->setCurrentIndex(0);
            if (!rules.contains({sceneId, QString()})) {
                for (auto it = rules.cbegin(); it != rules.cend(); ++it)
                    if (it.key().first == sceneId) { sources->setCurrentIndex(sources->findData(it.key().second)); break; }
            }
        }
        chooseClip();
    }
    void choices() {
        const QSignalBlocker a(origins), b(targets);
        const QString previous = origins->currentData().toString();
        OBSSourceAutoRelease current = obs_frontend_get_current_scene();
        origins->clear(); targets->clear();
        targets->addItem("Return to previous Program scene");
        obs_frontend_source_list list{};
        obs_frontend_get_scenes(&list);
        for (size_t i = 0; i < list.sources.num; ++i) {
            auto *s = list.sources.array[i];
            targets->addItem(name(s), id(s));
            if (!clipsIn(s, false).isEmpty()) origins->addItem(name(s), id(s));
        }
        obs_frontend_source_list_free(&list);
        for (auto i = rules.cbegin(); i != rules.cend(); ++i) {
            const QString &scope = i.key().first;
            if (origins->findData(scope) < 0)
                origins->addItem(scope.isEmpty() ? "Any program scene (existing rules)" : i->sceneName + " (unavailable)", scope);
        }
        int index = origins->findData(previous);
        if (previous.isEmpty() || index < 0) index = origins->findData(id(current));
        if (index >= 0) origins->setCurrentIndex(index);
        chooseOrigin();
    }
    void changeRule(bool erase, bool enable) {
        const Key key = selection();
        QString description;
        if (erase) {
            if (!rules.remove(key)) return;
            description = "Media rule removed.";
        } else {
            const QString destId = targets->currentData().toString();
            const bool restore = returning();
            OBSSourceAutoRelease src = obs_get_source_by_uuid(key.second.toUtf8());
            OBSSourceAutoRelease dest = obs_get_source_by_uuid(destId.toUtf8());
            OBSSourceAutoRelease scene = obs_get_source_by_uuid(key.first.toUtf8());
            const bool follow = !key.first.isEmpty() && key.second.isEmpty();
            const Names clips = clipsIn(scene, false);
            if ((!follow && !media(src)) ||
                (!restore && (!dest || obs_source_removed(dest) || !obs_scene_from_source(dest) ||
                              obs_source_is_group(dest) || key.first == destId)) ||
                (!key.first.isEmpty() && (!scene || (follow ? clips.isEmpty() : !clips.contains(key.second))))) {
                choices(); notice("Selection changed. Choose an available media scene, clip and destination."); return;
            }
            const QString scope = scene ? name(scene) : "Any program scene";
            const QString clipName = follow ? "only visible clip" : name(src);
            // Saving a dedicated scene converts the old global rule for that selected clip.
            if (scene) {
                const Names visible = clipsIn(scene, true);
                const QString converted = follow && visible.size() == 1 ? visible.firstKey() : key.second;
                if (!converted.isEmpty()) {
                    rules.remove({QString(), converted});
                    if (follow) rules.remove({key.first, converted});
                }
                if (!follow) rules.remove({key.first, QString()});
            }
            const QString targetName = restore ? "previous Program scene" : name(dest);
            rules[key] = {scope, clipName, destId, targetName, restore};
            description = QString("Saved: %1 / %2 → %3.").arg(scope, clipName, targetName);
        }
        obs_frontend_save();
        settings->setChecked(false);
        if (rules.isEmpty()) pause();
        const bool alreadyEnabled = arm->isChecked();
        const bool enabling = enable && !emergency;
        buttons();
        if (rules.isEmpty()) { notice(description); return; }
        notice(description + (alreadyEnabled || enabling ? " Media enabled." : " Media paused. Click Enable media to watch."));
        if (alreadyEnabled) sync(true);
        else if (enabling) arm->setChecked(true);
    }
    static void ended(void *data, calldata_t *) {
        auto *w = static_cast<Watch *>(data);
        QMetaObject::invokeMethod(w->owner, [self=w->owner, source=w->id, gen=w->generation] {
            self->handleEnd(source, gen, false);
        }, Qt::QueuedConnection);
    }
    void confirm(const director_program::Observation &program) {
        if (pendingTarget.isEmpty()) return;
        const QString now = program.settled() ? id(program.scene) : QString();
        if (now == pendingTarget) {
            mediaProgramScene = now;
            notice(QString("OBS confirmed program scene %1.").arg(pendingName));
        } else if ((!now.isEmpty() && now != pendingOrigin) || pendingTime.elapsed() >= pendingTimeout)
            notice(QString("OBS did not confirm the switch to %1.").arg(pendingName));
        else return;
        pendingTarget.clear();
    }
    void handleEnd(const QString &clip, int gen, bool fromState) {
        if (gen != generation || !arm->isChecked() || !pendingTarget.isEmpty()) return;
        const auto program = director_program::observe();
        const auto &current = program.scene;
        if (!current || id(current) != origin) return;
        for (auto &watch : watches) {
            if (watch->id != clip || watch->handled) continue;
            OBSSourceAutoRelease src = obs_get_source_by_uuid(clip.toUtf8());
            if (!media(src) || obs_source_media_get_state(src) != OBS_MEDIA_STATE_ENDED) return;
            const Names visible = clipsIn(current, true);
            if (!program.canTake() && visible.contains(clip)) {
                watch->deferredEnd = true;
                return;
            }
            watch->deferredEnd = false;
            watch->handled = true;
            showCountdown();
            if (!visible.contains(clip)) {
                notice(QString("Ignored end of %1: hidden in %2.").arg(name(src), name(current))); return;
            }
            if (watch->followsScene && visible.size() != 1) {
                notice(QString("Ignored end of %1: more than one clip is visible in %2.").arg(name(src), name(current))); return;
            }
            observeProgram(program);
            const Rule &rule = watch->rule;
            if (rule.returnToPrevious &&
                (programScene != origin || previousProgramScene.isEmpty() || previousProgramScene == origin)) {
                notice("No previous Program scene is available for this playback."); return;
            }
            const QString destination = rule.returnToPrevious ? previousProgramScene : rule.target;
            OBSSourceAutoRelease dest = obs_get_source_by_uuid(destination.toUtf8());
            if (!dest || obs_source_removed(dest) || !obs_scene_from_source(dest) || obs_source_is_group(dest)) {
                notice(rule.returnToPrevious ? "The previous Program scene is unavailable." :
                       QString("Destination %1 is unavailable. Edit the media rule.").arg(rule.targetName)); return;
            }
            if (dest.Get() == current.Get()) return;
            // Publish the settled clip before its return transition can hide it from the voice worker.
            publishProgram(program);
            pendingOrigin = origin; pendingTarget = id(dest); pendingName = name(dest); pendingTime.start();
            pendingTimeout = std::clamp<int64_t>(director_program::configuredDuration(dest), 1500, 118000) + 2000;
            notice(QString("%1 ended in %2 (%3). Requesting %4.").arg(name(src), name(current),
                   fromState ? "playback state" : "OBS event", pendingName));
            // The frontend call can synchronously replace the current scene and its watches.
            obs_frontend_set_current_scene(dest);
            return;
        }
    }
    void sync(bool force = false) {
        if (!arm->isChecked()) return;
        OBSSourceAutoRelease current = obs_frontend_get_current_scene();
        const QString now = id(current);
        const bool follow = !now.isEmpty() && rules.contains({now, QString()});
        Names visible;
        if (follow) visible = clipsIn(current, true);
        const QString candidate = follow && visible.size() == 1 ? visible.firstKey() : QString();
        const int count = follow ? int(visible.size()) : -1;
        if (!force && now == origin && candidate == autoClip && count == autoCount) return;
        showCountdown();
        ++generation; watches.clear(); origin = now; autoClip = candidate; autoCount = count;
        if (!current) return;
        if (!follow) visible = clipsIn(current, true);
        QStringList watching;
        for (auto it = rules.cbegin(); it != rules.cend(); ++it) {
            const auto &[scope, configuredClip] = it.key();
            const QString clip = configuredClip.isEmpty() ? candidate : configuredClip;
            if (clip.isEmpty()) continue;
            if (configuredClip.isEmpty() && rules.contains({now, clip})) continue;
            if (scope.isEmpty()) {
                if (rules.contains({now, clip}) || (follow && visible.contains(clip))) continue;
            } else if (scope != now) continue;
            OBSSourceAutoRelease src = obs_get_source_by_uuid(clip.toUtf8());
            if (!media(src)) {
                if (scope == now) watching << it->sourceName + " (unavailable)";
                continue;
            }
            auto w = std::make_unique<Watch>();
            w->owner = this; w->generation = generation; w->id = clip; w->rule = it.value();
            w->followsScene = configuredClip.isEmpty();
            w->ended.Connect(obs_source_get_signal_handler(src), "media_ended", ended, w.get());
            auto state = obs_source_media_get_state(src);
            w->playing = visible.contains(clip) && state == OBS_MEDIA_STATE_PLAYING;
            w->handled = state == OBS_MEDIA_STATE_ENDED;
            if (scope == now || visible.contains(clip)) {
                QString label = name(src);
                if (!visible.contains(clip)) label += " (hidden)";
                else if (w->playing) label += " (playing)";
                else if (w->handled) label += " (already ended; waiting for replay)";
                watching << label;
            }
            watches.push_back(std::move(w));
        }
        QString text = watching.isEmpty() ? QString("Media enabled. Waiting for a configured scene. Program: %1.").arg(name(current))
                                          : QString("Watching %1 in %2.").arg(watching.join(", "), name(current));
        if (follow && candidate.isEmpty())
            text = QString("%1 has %2 visible media clips. Show one clip or choose a named clip in Media rules.").arg(name(current)).arg(visible.size());
        notice(text);
    }
    void tick() {
        observeProgram(director_program::observe());
        sync();
        if (watches.empty()) return;
        OBSSourceAutoRelease current = obs_frontend_get_current_scene();
        const Names visible = pendingTarget.isEmpty() && id(current) == origin ? clipsIn(current, true) : Names{};
        QString remaining;
        bool havePlayingClip = false;
        for (auto &w : watches) {
            OBSSourceAutoRelease src = obs_get_source_by_uuid(w->id.toUtf8());
            if (!media(src)) continue;
            auto state = obs_source_media_get_state(src);
            if (state == OBS_MEDIA_STATE_PLAYING) {
                w->playing = true; w->handled = false; w->deferredEnd = false;
                if (visible.contains(w->id)) {
                    remaining = havePlayingClip ? QString() : remainingTime(src);
                    havePlayingClip = true;
                }
            }
            else if (state == OBS_MEDIA_STATE_ENDED && (w->playing || w->deferredEnd) && !w->handled) {
                const QString clip = w->id;
                handleEnd(clip, generation, true); return;
            } else if (state != OBS_MEDIA_STATE_PAUSED && state != OBS_MEDIA_STATE_BUFFERING) {
                w->playing = false;
                w->deferredEnd = false;
            }
        }
        showCountdown(remaining);
    }
public:
    MediaRules(QWidget *parent, std::function<void(const director_program::Observation &)> publishProgram)
        : QWidget(parent), publishProgram(std::move(publishProgram)) {
        auto *box = new QVBoxLayout(this); box->setContentsMargins(0,0,0,0);
        auto *bar = new QHBoxLayout; box->addLayout(bar);
        settings = new QPushButton(this); settings->setCheckable(true); bar->addWidget(settings);
        arm = new QPushButton(this); arm->setCheckable(true); arm->setObjectName("directorMediaEnable"); bar->addWidget(arm);
        settings->setObjectName("directorMediaSettings");
        editor = new QWidget(this); box->addWidget(editor); editor->hide();
        auto *form = new QFormLayout(editor); form->setContentsMargins(0,0,0,0);
        origins = new QComboBox(editor); sources = new QComboBox(editor); targets = new QComboBox(editor);
        origins->setObjectName("directorMediaScene"); sources->setObjectName("directorMediaSource"); targets->setObjectName("directorMediaTarget");
        origins->setPlaceholderText("Choose a media scene"); sources->setPlaceholderText("Choose a clip"); targets->setPlaceholderText("Choose a scene");
        form->addRow("Media scene", origins); form->addRow("When this clip ends", sources); form->addRow("Switch program to", targets);
        auto *actions = new QHBoxLayout; form->addRow(actions);
        saveEnable = new QPushButton("Save and enable", editor); saveEnable->setObjectName("directorMediaSaveEnable"); actions->addWidget(saveEnable);
        save = new QPushButton("Save", editor); save->setObjectName("directorMediaSave"); actions->addWidget(save);
        remove = new QPushButton("Remove", editor); actions->addWidget(remove);
        status = new QLabel(this); status->setWordWrap(true); box->addWidget(status); status->hide();
        countdown = new QLabel(this);
        countdown->setObjectName("directorMediaCountdown");
        box->addWidget(countdown);
        countdown->hide();
        connect(settings, &QPushButton::toggled, this, [this](bool open) { if (open) choices(); editor->setVisible(open); });
        connect(arm, &QPushButton::toggled, this, [this](bool on) {
            ++generation; watches.clear(); origin.clear();
            if (on) { clock.start(150); sync(true); }
            else { clock.stop(); showCountdown(); notice("Media switching paused."); }
            buttons();
        });
        connect(&clock, &QTimer::timeout, this, [this]{ tick(); });
        connect(origins, &QComboBox::currentIndexChanged, this, [this]{ chooseOrigin(); });
        connect(sources, &QComboBox::currentIndexChanged, this, [this]{ chooseClip(); });
        connect(targets, &QComboBox::currentIndexChanged, this, [this]{ buttons(); });
        connect(saveEnable, &QPushButton::clicked, this, [this]{ changeRule(false, true); });
        connect(save, &QPushButton::clicked, this, [this]{ changeRule(false, false); });
        connect(remove, &QPushButton::clicked, this, [this]{ changeRule(true, false); });
        buttons();
    }
    void observeProgram(const director_program::Observation &program) {
        if (collectionChanging) return;
        if (program.settled()) {
            const QString now = id(program.scene);
            if (now != programScene) {
                previousProgramScene = programScene;
                programScene = now;
                mediaProgramScene.clear();
            }
        }
        confirm(program);
    }
    bool takeMediaProgramOrigin(obs_source_t *scene) {
        if (mediaProgramScene.isEmpty() || mediaProgramScene != id(scene)) return false;
        mediaProgramScene.clear();
        return true;
    }
    void bind() {
        observeProgram(director_program::observe());
        sync();
    }
    void collection(bool changing) {
        collectionChanging = changing;
        programScene.clear();
        previousProgramScene.clear();
        mediaProgramScene.clear();
        pendingTarget.clear();
        if (changing) pause();
        else bind();
    }
    void pause() { arm->setChecked(false); buttons(); }
    void setEmergency(bool on) { emergency = on; if (on) pause(); buttons(); }
    void persist(obs_data_t *data, bool saving) {
        constexpr char key[] = "the-director-media-rules";
        if (saving) {
            OBSDataArrayAutoRelease rows = obs_data_array_create();
            for (auto i=rules.cbegin(); i!=rules.cend(); ++i) {
                OBSDataAutoRelease row = obs_data_create();
                obs_data_set_string(row,"scene",i.key().first.toUtf8()); obs_data_set_string(row,"sceneName",i->sceneName.toUtf8());
                obs_data_set_string(row,"source",i.key().second.toUtf8()); obs_data_set_string(row,"target",i->target.toUtf8());
                obs_data_set_string(row,"sourceName",i->sourceName.toUtf8()); obs_data_set_string(row,"targetName",i->targetName.toUtf8());
                if (i->returnToPrevious) obs_data_set_bool(row,"returnToPrevious",true);
                obs_data_array_push_back(rows,row);
            }
            obs_data_set_array(data,key,rows);
        } else {
            pause(); rules.clear(); settings->setChecked(false);
            programScene.clear(); previousProgramScene.clear(); mediaProgramScene.clear(); pendingTarget.clear();
            OBSDataArrayAutoRelease rows = obs_data_get_array(data,key);
            for (size_t i=0; rows && i<obs_data_array_count(rows); ++i) {
                OBSDataAutoRelease row = obs_data_array_item(rows,i);
                auto field = [&](const char *key) { return QString::fromUtf8(obs_data_get_string(row,key)); };
                Key ids{field("scene"), field("source")};
                const bool restore = obs_data_get_bool(row,"returnToPrevious");
                if ((!ids.second.isEmpty() || !ids.first.isEmpty()) && (restore || !field("target").isEmpty()))
                    rules[ids] = {field("sceneName"), field("sourceName"), field("target"), field("targetName"), restore};
            }
            buttons();
            notice(rules.isEmpty() ? QString() : QString("%1 saved media rule(s). Media paused. Click Enable media to watch.").arg(rules.size()));
        }
    }
};
