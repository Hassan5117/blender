/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup draw_engine
 *
 * Disk-serialized static LightCache baking job for Goo Engine.
 */

#include <string>

#include "DRW_engine.hh"
#include "DRW_render.hh"

#include "BKE_global.hh"
#include "BKE_lightprobe.h"

#include "DNA_lightprobe_types.h"
#include "DNA_scene_types.h"

#include "BLI_math_matrix_types.hh"
#include "BLI_mutex.hh"
#include "BLI_threads.h"
#include "BLI_time.h"

#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "GPU_capabilities.hh"
#include "GPU_context.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "wm_window.hh"

#include "draw_view.hh"

#include "goo_instance.hh"
#include "goo_lightcache.hh"

namespace blender {

namespace goo {

/**
 * Encapsulates isolated depsgraph evaluation, GPU capture, CPU readback, and thread-safe
 * transfer of baked `LightCache` data onto `Scene::eevee.light_cache_data`.
 */
class LightBake {
 private:
  Depsgraph *depsgraph_ = nullptr;
  Scene *scene_ = nullptr;
  int frame_ = 0;
  int delay_ms_ = 0;
  bool bake_volumes_ = true;
  std::string &report_;

  GHOST_IContext *gl_context_ = nullptr;
  GPUContext *gpu_context_ = nullptr;

  /** Main-thread snapshot of previous cache used when preserving volumes under CUBEMAPS bake. */
  LightCache *prev_cache_copy_ = nullptr;
  /** Result produced during `run()` and moved to `scene_->eevee.light_cache_data` in `update()`. */
  LightCache *bake_result_ = nullptr;
  Mutex result_mutex_;

 public:
  LightBake(Main *bmain,
            ViewLayer *view_layer,
            Scene *scene,
            bool bake_volumes,
            bool run_as_job,
            std::string &report,
            int frame,
            int delay_ms = 0)
      : depsgraph_(DEG_graph_new(bmain, scene, view_layer, DAG_EVAL_RENDER)),
        scene_(scene),
        frame_(frame),
        delay_ms_(delay_ms),
        bake_volumes_(bake_volumes),
        report_(report)
  {
    BLI_assert(BLI_thread_is_main());

    if (!bake_volumes_ && scene_ != nullptr && scene_->eevee.light_cache_data != nullptr) {
      prev_cache_copy_ = BKE_lightcache_copy(scene_->eevee.light_cache_data);
    }

    if (run_as_job && !GPU_use_main_context_workaround()) {
      /* Must be created on the main thread before spawning the bake worker thread. */
      gl_context_ = WM_system_gpu_context_create();
      wm_window_reset_drawable();
    }
  }

  ~LightBake()
  {
    BLI_assert(BLI_thread_is_main());
    if (gl_context_ != nullptr) {
      WM_system_gpu_context_dispose(gl_context_);
      gl_context_ = nullptr;
    }
    BKE_lightcache_free(prev_cache_copy_);
    prev_cache_copy_ = nullptr;
    BKE_lightcache_free(bake_result_);
    bake_result_ = nullptr;
    DEG_graph_free(depsgraph_);
  }

  /**
   * Called on the main thread during timer updates and job completion.
   * Transfers ownership of the baked `LightCache` to `scene_->eevee.light_cache_data`.
   */
  void update()
  {
    BLI_assert(BLI_thread_is_main());
    if (scene_ == nullptr) {
      return;
    }

    LightCache *new_cache = nullptr;
    {
      std::scoped_lock lock(result_mutex_);
      new_cache = bake_result_;
      bake_result_ = nullptr;
    }
    if (new_cache == nullptr) {
      return;
    }

    BKE_lightcache_free(scene_->eevee.light_cache_data);
    scene_->eevee.light_cache_data = new_cache;
    BKE_scene_lightcache_info_update(&scene_->eevee);

    DEG_id_tag_update(&scene_->id, ID_RECALC_SYNC_TO_EVAL);
    WM_main_add_notifier(NC_SCENE | ND_RENDER_OPTIONS, scene_);
  }

  /**
   * Execute the bake on the current (main or worker) thread.
   */
  void run(const bool *stop = nullptr, bool *do_update = nullptr, float *progress = nullptr)
  {
    DEG_graph_relations_update(depsgraph_);
    DEG_evaluate_on_framechange(depsgraph_, frame_);

    if (delay_ms_ > 0) {
      BLI_time_sleep_ms(delay_ms_);
    }

    auto is_cancelled = [&]() { return (G.is_break == true) || ((stop != nullptr) && *stop); };
    if (is_cancelled()) {
      delete_resources();
      return;
    }

    DRWContext draw_ctx(DRWContext::CUSTOM, depsgraph_, int2(64, 64));

    context_enable();
    DRW_custom_pipeline_begin(draw_ctx, depsgraph_);

    draw::Manager &manager = *DRW_manager_get();
    draw::View::default_set(float4x4::identity(), float4x4::identity());

    auto *instance = new goo::Instance();
    instance->set_light_bake(true);
    instance->init();

    manager.begin_sync();
    instance->begin_sync();
    DRW_render_object_iter(
        nullptr,
        depsgraph_,
        [&](draw::ObjectRef &ob_ref, RenderEngine * /*engine*/, Depsgraph * /*depsgraph*/) {
          instance->object_sync(ob_ref, manager);
        });
    instance->end_sync();
    manager.end_sync();

    DRW_submission_start();
    LightCache *result = instance->bake_light_cache(manager, prev_cache_copy_, bake_volumes_);
    DRW_submission_end();

    /* Free GPU resources while DRWContext and GPUContext are still active. */
    delete instance;
    DRW_custom_pipeline_end(draw_ctx);
    context_disable();

    {
      std::scoped_lock lock(result_mutex_);
      BKE_lightcache_free(bake_result_);
      bake_result_ = result;
    }

    if (do_update != nullptr) {
      *do_update = true;
    }
    if (progress != nullptr) {
      *progress = 1.0f;
    }

    if (is_cancelled()) {
      report_ = "";
    }

    delete_resources();
  }

 private:
  void context_enable(bool render_begin = true)
  {
    if (GPU_use_main_context_workaround() && !BLI_thread_is_main()) {
      GPU_context_main_lock();
      DRW_gpu_context_enable();
    }
    else if (gl_context_ == nullptr) {
      DRW_gpu_context_enable();
    }
    else {
      DRW_system_gpu_render_context_enable(gl_context_);
      if (gpu_context_ == nullptr) {
        gpu_context_ = GPU_context_create(nullptr, gl_context_);
      }
      DRW_blender_gpu_render_context_enable(gpu_context_);
    }

    if (render_begin) {
      GPU_render_begin();
    }
  }

  void context_disable()
  {
    if (GPU_use_main_context_workaround() && !BLI_thread_is_main()) {
      DRW_gpu_context_disable();
      GPU_render_end();
      GPU_context_main_unlock();
    }
    else if (gl_context_ == nullptr) {
      DRW_gpu_context_disable();
      GPU_render_end();
    }
    else {
      DRW_blender_gpu_render_context_disable(gpu_context_);
      GPU_render_end();
      DRW_system_gpu_render_context_disable(gl_context_);
    }
  }

  void delete_resources()
  {
    if (gl_context_ == nullptr) {
      return;
    }

    if (gpu_context_ != nullptr) {
      context_enable(false);
      GPU_context_discard(gpu_context_);
      gpu_context_ = nullptr;
      DRW_system_gpu_render_context_disable(gl_context_);
    }
    WM_system_gpu_context_dispose(gl_context_);
    gl_context_ = nullptr;
  }
};

}  // namespace goo

using namespace blender::goo;

wmJob *GOO_lightbake_job_create(wmWindowManager *wm,
                                wmWindow *win,
                                Main *bmain,
                                ViewLayer *view_layer,
                                Scene *scene,
                                bool bake_volumes,
                                std::string &report,
                                int delay_ms,
                                int frame)
{
  /* Do not bake if a render job is currently running. */
  if (WM_jobs_test(wm, scene, WM_JOB_TYPE_RENDER)) {
    return nullptr;
  }

  WM_jobs_stop_type(wm, nullptr, WM_JOB_TYPE_LIGHT_BAKE);

  wmJob *wm_job = WM_jobs_get(wm,
                              win,
                              scene,
                              "Baking lighting...",
                              WM_JOB_EXCL_RENDER | WM_JOB_PRIORITY | WM_JOB_PROGRESS,
                              WM_JOB_TYPE_LIGHT_BAKE);

  LightBake *bake = new LightBake(
      bmain, view_layer, scene, bake_volumes, true, report, frame, delay_ms);

  WM_jobs_customdata_set(wm_job, bake, GOO_lightbake_job_data_free);
  WM_jobs_timer(wm_job, 0.4, NC_SCENE | NA_EDITED, 0);
  WM_jobs_callbacks(wm_job, GOO_lightbake_job, nullptr, GOO_lightbake_update, GOO_lightbake_update);

  G.is_break = false;

  return wm_job;
}

void *GOO_lightbake_job_data_alloc(Main *bmain,
                                   ViewLayer *view_layer,
                                   Scene *scene,
                                   bool bake_volumes,
                                   std::string &report,
                                   int frame)
{
  LightBake *bake = new LightBake(bmain, view_layer, scene, bake_volumes, false, report, frame);
  return reinterpret_cast<void *>(bake);
}

void GOO_lightbake_job_data_free(void *job_data)
{
  delete static_cast<LightBake *>(job_data);
}

void GOO_lightbake_update(void *job_data)
{
  static_cast<LightBake *>(job_data)->update();
}

void GOO_lightbake_job(void *job_data, wmJobWorkerStatus *worker_status)
{
  static_cast<LightBake *>(job_data)->run(
      &worker_status->stop, &worker_status->do_update, &worker_status->progress);
}

}  // namespace blender
