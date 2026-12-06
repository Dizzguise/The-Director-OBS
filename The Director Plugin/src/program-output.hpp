#pragma once

#include <obs.hpp>
#include <obs-frontend-api.h>
#include <cstring>

namespace director_program {

struct Observation {
    OBSSourceAutoRelease scene;
    OBSSourceAutoRelease output;
    OBSSourceAutoRelease destination;
    bool transitioning = false;

    static bool matches(obs_source_t *output, obs_source_t *scene)
    {
        // OBS can place a private Studio Mode duplicate on output.
        return output && scene && std::strcmp(obs_source_get_name(output), obs_source_get_name(scene)) == 0;
    }

    bool settled() const
    {
        return !transitioning && scene && !obs_source_removed(scene) && matches(output, scene);
    }

    bool canTake() const { return settled(); }
};

inline Observation observe()
{
    Observation result;
    result.scene = obs_frontend_get_current_scene();
    OBSSourceAutoRelease transition = obs_get_output_source(0);
    if (!transition || obs_source_get_type(transition) != OBS_SOURCE_TYPE_TRANSITION) return result;

    result.output = obs_transition_get_source(transition, OBS_TRANSITION_SOURCE_A);
    result.destination = obs_transition_get_source(transition, OBS_TRANSITION_SOURCE_B);
    const float time = obs_transition_get_time(transition);
    // In Studio Mode OBS can reject a take while its previous transition
    // clock is still running, even after the old destination was cleared.
    result.transitioning = result.destination || obs_transition_is_active(transition) ||
                           (obs_frontend_preview_program_mode_active() && time > 0.0f && time < 1.0f);
    return result;
}

inline int64_t configuredDuration(obs_source_t *target)
{
    const auto fallback = obs_frontend_get_transition_duration();
    OBSDataAutoRelease settings = obs_source_get_private_settings(target);
    const char *overrideName = obs_data_get_string(settings, "transition");
    if (!overrideName || !*overrideName) return fallback;

    obs_frontend_source_list transitions{};
    obs_frontend_get_transitions(&transitions);
    bool found = false;
    for (size_t i = 0; i < transitions.sources.num; ++i) {
        if (std::strcmp(obs_source_get_name(transitions.sources.array[i]), overrideName) == 0) {
            found = true;
            break;
        }
    }
    obs_frontend_source_list_free(&transitions);
    if (!found) return fallback;
    obs_data_set_default_int(settings, "transition_duration", 300);
    return obs_data_get_int(settings, "transition_duration");
}

} // namespace director_program
