/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup draw_engine
 */

#pragma once

#include <string>

namespace blender {

struct Main;
struct Scene;
struct ViewLayer;
struct wmJob;
struct wmJobWorkerStatus;
struct wmWindow;
struct wmWindowManager;

/**
 * Create an asynchronous window-manager job to bake static Goo Engine indirect lighting
 * (world/sphere cubemaps and optional irradiance volumes) into `scene->eevee.light_cache_data`.
 * Must run on the main thread because it may allocate a background GPU context.
 */
wmJob *GOO_lightbake_job_create(wmWindowManager *wm,
                                wmWindow *win,
                                Main *bmain,
                                ViewLayer *view_layer,
                                Scene *scene,
                                bool bake_volumes,
                                std::string &report,
                                int delay_ms,
                                int frame);

/**
 * Allocate synchronous light-bake job data on the main thread without creating an extra context.
 */
void *GOO_lightbake_job_data_alloc(Main *bmain,
                                   ViewLayer *view_layer,
                                   Scene *scene,
                                   bool bake_volumes,
                                   std::string &report,
                                   int frame);

/** Free job data returned by `GOO_lightbake_job_data_alloc`. */
void GOO_lightbake_job_data_free(void *job_data);

/** Transfer finished baked LightCache onto the original Scene on the main thread. */
void GOO_lightbake_update(void *job_data);

/** Execute the Goo Engine LightCache bake job (main or worker thread). */
void GOO_lightbake_job(void *job_data, wmJobWorkerStatus *worker_status);

}  // namespace blender
