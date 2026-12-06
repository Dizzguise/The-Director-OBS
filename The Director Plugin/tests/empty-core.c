/* Keep OBS 33's ordered core loader walking while excluding hardware modules. */
#include <obs-module.h>
OBS_DECLARE_MODULE()
bool obs_module_load(void) { return true; }
