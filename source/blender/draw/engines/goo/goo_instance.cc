/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup draw_engine
 */

#include <algorithm>
#include <cmath>

#include "BKE_material.hh"
#include "BKE_node.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_node_runtime.hh"
#include "BKE_object.hh"

#include "BLI_math_matrix.hh"

#include "DEG_depsgraph_query.hh"

#include "DNA_curves_types.h"
#include "DNA_layer_types.h"
#include "DNA_lightprobe_types.h"
#include "DNA_material_types.h"
#include "DNA_modifier_types.h"
#include "DNA_node_types.h"
#include "DNA_object_types.h"
#include "DNA_particle_types.h"
#include "DNA_scene_types.h"
#include "DNA_view3d_types.h"
#include "DNA_world_types.h"

#include "GPU_context.hh"
#include "GPU_capabilities.hh"
#include "GPU_framebuffer.hh"
#include "GPU_shader.hh"
#include "GPU_texture.hh"

#include "draw_cache.hh"
#include "draw_common.hh"
#include "draw_view_data.hh"

#include "../eevee/eevee_defines.hh"

#include "goo_defines.hh"
#include "goo_instance.hh"
#include "goo_shader.hh"

namespace blender::goo {

static float4 extract_world_ambient(const World *world)
{
  if (world == nullptr) {
    return float4(0.05f, 0.05f, 0.05f, 1.0f);
  }
  float3 color(world->horr, world->horg, world->horb);
  if (world->nodetree != nullptr && world->nodetree->runtime != nullptr) {
    for (const bNode *node : world->nodetree->all_nodes()) {
      if (node->type_legacy == SH_NODE_BACKGROUND) {
        const bNodeSocket *color_sock = bke::node_find_socket(*node, SOCK_IN, "Color"_ustr);
        const bNodeSocket *strength_sock = bke::node_find_socket(*node, SOCK_IN, "Strength"_ustr);
        float strength = 1.0f;
        if (strength_sock != nullptr && strength_sock->link == nullptr &&
            strength_sock->default_value != nullptr)
        {
          strength = static_cast<const bNodeSocketValueFloat *>(strength_sock->default_value)
                         ->value;
        }
        if (color_sock != nullptr && color_sock->link == nullptr &&
            color_sock->default_value != nullptr)
        {
          const auto *val = static_cast<const bNodeSocketValueRGBA *>(color_sock->default_value);
          color = float3(val->value[0], val->value[1], val->value[2]) * strength;
        }
        else {
          color = float3(0.12f, 0.13f, 0.16f) * strength;
        }
        break;
      }
    }
  }
  return float4(color, 1.0f);
}

void Instance::compute_extents(const Scene *scene, int2 output_extent)
{
  output_extent_ = math::max(output_extent, int2(1));
  overscan_px_ = 0;
  if (scene != nullptr && (scene->eevee.flag & SCE_EEVEE_OVERSCAN) != 0 &&
      scene->eevee.overscan > 0.0f)
  {
    const int max_dim = std::max(output_extent_.x, output_extent_.y);
    const int raw_px = int(std::lround(float(max_dim) * (scene->eevee.overscan / 100.0f)));
    const int max_px = std::max(0, (GPU_max_texture_size() - max_dim) / 2);
    overscan_px_ = std::clamp(raw_px, 0, max_px);
  }
  render_extent_ = output_extent_ + int2(overscan_px_ * 2);
}

float4x4 Instance::overscan_winmat(const float4x4 &base_winmat) const
{
  float4x4 winmat = base_winmat;
  if (overscan_px_ > 0 && render_extent_.x > 0 && render_extent_.y > 0) {
    const float sx = float(output_extent_.x) / float(render_extent_.x);
    const float sy = float(output_extent_.y) / float(render_extent_.y);
    float4x4 scale = float4x4::identity();
    scale[0][0] = sx;
    scale[1][1] = sy;
    winmat = scale * base_winmat;
  }
  return winmat;
}

void Instance::init()
{
  draw_ctx = DRW_context_get();

  const Scene *scene = draw_ctx->scene;
  const ViewLayer *vl = draw_ctx->view_layer;
  const World *world = (vl && vl->world_override) ? vl->world_override :
                                                    (scene ? scene->world : nullptr);
  world_color_ = extract_world_ambient(world);

  use_sky_ = (vl == nullptr) || ((vl->layflag & SCE_LAY_SKY) != 0);
  use_solid_ = (vl == nullptr) || ((vl->layflag & SCE_LAY_SOLID) != 0);
  use_strand_ = (vl == nullptr) || ((vl->layflag & SCE_LAY_STRAND) != 0);
  if (!use_sky_) {
    world_color_ = float4(0.0f, 0.0f, 0.0f, 1.0f);
  }

  if (is_light_bake_) {
    is_image_render_ = false;
    is_viewport_image_render_ = false;
    is_viewport_compositor_enabled_ = false;
    film_transparent_ = false;
    output_extent_ = int2(64);
    render_extent_ = int2(64);
    overscan_px_ = 0;
  }
  else {
    is_image_render_ = draw_ctx->is_scene_render();
    is_viewport_image_render_ = draw_ctx->is_viewport_image_render();
    is_viewport_compositor_enabled_ = !is_image_render_ &&
                                      draw_ctx->is_viewport_compositor_enabled();
    film_transparent_ = (scene != nullptr) && (scene->r.alphamode == R_ALPHAPREMUL) &&
                        (is_image_render_ || draw_ctx->v3d == nullptr ||
                         draw_ctx->v3d->shading.type == OB_RENDER);

    compute_extents(scene, int2(draw_ctx->viewport_size_get()));
  }
  bloom.init(scene, render_extent_);
}

void Instance::begin_sync()
{
  material_subs_.clear();
  gpumat_subs_.clear();
  refract_subs_.clear();
  prepass_mat_subs_.clear();
  has_refract_draws_ = false;
  has_blend_draws_ = false;
  has_blend_refract_draws_ = false;
  prepass_depth_ptr_ = nullptr;
  scene_color_ptr_ = nullptr;
  materials.begin_sync();

  const bool deferred_compile = use_deferred_compile();
  const ViewLayer *vl = draw_ctx->view_layer;

  LookdevParameters lookdev_params;
  bool use_lookdev_world = false;
  if (!is_image_render_ && !is_light_bake_ && draw_ctx->v3d != nullptr &&
      (vl == nullptr || vl->world_override == nullptr))
  {
    lookdev_params = LookdevParameters(draw_ctx->v3d);
    use_lookdev_world = !lookdev_params.show_scene_world;
  }

  World *world = (vl && vl->world_override) ? vl->world_override :
                                              (draw_ctx->scene ? draw_ctx->scene->world : nullptr);
  if (use_lookdev_world) {
    if (lookdev_world_.sync(lookdev_params)) {
      probes.mark_dirty();
      taa_history_valid_ = false;
    }
    else if (prev_lookdev_params_ != lookdev_params) {
      taa_history_valid_ = false;
    }
    world = lookdev_world_.world_get();
  }
  else if (!prev_lookdev_params_.lighting_equals(lookdev_params)) {
    probes.mark_dirty();
    taa_history_valid_ = false;
  }
  else if (prev_lookdev_params_ != lookdev_params) {
    taa_history_valid_ = false;
  }
  if (assign_if_different(prev_world_ptr_, static_cast<const World *>(world))) {
    probes.mark_dirty();
    taa_history_valid_ = false;
  }
  prev_lookdev_params_ = lookdev_params;

  use_scene_lights_ = is_image_render_ || is_light_bake_ || (draw_ctx->v3d == nullptr) ||
                      V3D_USES_SCENE_LIGHTS(draw_ctx->v3d);
  if (assign_if_different(prev_use_scene_lights_, use_scene_lights_)) {
    probes.mark_dirty();
    taa_history_valid_ = false;
  }

  world_color_ = use_sky_ ? extract_world_ambient(world) : float4(0.0f, 0.0f, 0.0f, 1.0f);
  GPUMaterial *world_mat = use_sky_ ? materials.world_get(world, deferred_compile) : nullptr;
  has_world_shader_ = (world_mat != nullptr);

  const float view_clip_end =
      (draw_ctx->v3d && (!draw_ctx->rv3d || draw_ctx->rv3d->persp != RV3D_CAMOB)) ?
          draw_ctx->v3d->clip_end :
          100.0f;
  const bool pass_is_image_render = is_image_render_ && !is_light_bake_;
  render_passes.init(draw_ctx->scene,
                     vl,
                     draw_ctx->v3d,
                     pass_is_image_render,
                     world_color_,
                     has_world_shader_,
                     use_sky_,
                     view_clip_end,
                     is_viewport_compositor_enabled_);
  lights.begin_sync(
      draw_ctx->scene, world_color_, render_passes.ao_pass_enabled() ? render_passes.ao_distance() : 0.0f);
  probes.begin_sync(draw_ctx->scene,
                    lookdev_params,
                    has_world_shader_,
                    use_sky_,
                    is_image_render_,
                    is_light_bake_);
  ssr.init_buffers(render_extent_, !is_light_bake_ && probes.ssr_enabled(), probes, lights);
  sss.begin_sync(probes);
  motion_blur.begin_sync(draw_ctx->scene, vl, pass_is_image_render);
  volume.begin_sync(
      draw_ctx->scene, world, materials, probes, lights, render_extent_, deferred_compile);
  render_passes.begin_sync(vl, pass_is_image_render);

  if (dummy_depth_tx_.ensure_2d(gpu::TextureFormat::SFLOAT_32_DEPTH,
                                int2(1),
                                GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT))
  {
    dummy_depth_tx_.clear(float4(1.0f));
  }
  if (dummy_color_tx_.ensure_2d(gpu::TextureFormat::SFLOAT_16_16_16_16,
                                int2(1),
                                GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT))
  {
    dummy_color_tx_.clear(float4(0.0f));
  }
  if (dummy_horizon_tx_.ensure_2d(gpu::TextureFormat::UNORM_8_8_8_8,
                                  int2(1),
                                  GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT))
  {
    dummy_horizon_tx_.clear(float4(0.0f));
  }
  gtao_horizon_ptr_ = dummy_horizon_tx_;
  scene_color_ptr_ = dummy_color_tx_;

  ShaderModule &sh = ShaderModule::get();

  prepass_ps_.init();
  prepass_ps_.state_set(DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL);
  prepass_cull_sub_ = &prepass_ps_.sub("PrepassCull");
  prepass_cull_sub_->state_set(DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL |
                                   DRW_STATE_CULL_BACK,
                               1);
  prepass_cull_sub_->shader_set(sh.shadow_mesh.get());
  probes.bind_ubo(*prepass_cull_sub_);
  prepass_nocull_sub_ = &prepass_ps_.sub("PrepassNoCull");
  prepass_nocull_sub_->state_set(DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL, 1);
  prepass_nocull_sub_->shader_set(sh.shadow_mesh.get());
  probes.bind_ubo(*prepass_nocull_sub_);
  prepass_curves_sub_ = &prepass_ps_.sub("PrepassCurves");
  prepass_curves_sub_->state_set(DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL, 1);
  prepass_curves_sub_->shader_set(sh.shadow_curves.get());
  probes.bind_ubo(*prepass_curves_sub_);

  surface_ps_.init();
  surface_ps_.state_set(DRW_STATE_WRITE_COLOR | DRW_STATE_WRITE_DEPTH |
                        DRW_STATE_DEPTH_LESS_EQUAL);
  surface_ps_.shader_set(sh.surface_flat.get());
  surface_ps_.push_constant("world_color", world_color_);

  refract_ps_.init();
  refract_ps_.state_set(DRW_STATE_WRITE_COLOR | DRW_STATE_WRITE_DEPTH |
                        DRW_STATE_DEPTH_LESS_EQUAL);

  blend_ps_.init();

  if (world_mat != nullptr) {
    DRW_manager_get()->register_layer_attributes(world_mat);
    auto init_world_pass = [&](PassSimple &pass, DRWState state, bool is_capture) {
      pass.init();
      pass.state_set(state);
      pass.material_set(*DRW_manager_get(), world_mat, false);
      pass.bind_texture(RBUFS_UTILITY_TEX_SLOT, sh.utility_tx);
      pass.bind_ubo(GOO_LIGHT_UBO_SLOT, lights.light_buf());
      pass.bind_ubo(GOO_SHADOW_UBO_SLOT, lights.shadow_buf());
      if (is_capture) {
        probes.bind_dummy_resources(pass);
      }
      else {
        probes.bind_world_resources(pass);
      }
      render_passes.bind_resources(pass);
      pass.bind_texture(
          GOO_SHADOW_TEX_SLOT, lights.shadow_tx_ptr(), GPUSamplerState::default_sampler());
      pass.bind_texture(
          GOO_SHADOW_ID_TEX_SLOT, lights.shadow_id_tx_ptr(), GPUSamplerState::default_sampler());
      pass.bind_texture(
          GOO_DEPTH_TEX_SLOT, &prepass_depth_ptr_, GPUSamplerState::default_sampler());
      pass.bind_texture(
          GOO_SCENE_COLOR_TEX_SLOT, dummy_color_tx_, GPUSamplerState::default_sampler());
      pass.bind_texture(
          GOO_HORIZON_TEX_SLOT, dummy_horizon_tx_, GPUSamplerState::default_sampler());
      pass.push_constant("goo_light_groups", int4(0, 0, 0, 1));
      pass.push_constant("goo_light_group_shadows", int4(0, 0, 0, 1));
      pass.push_constant("goo_alpha_threshold", 0.0f);
      pass.push_constant("goo_material_flags", 0);
      pass.push_constant("goo_refraction_depth", 0.0f);
      pass.push_constant("goo_material_hash", 0.0f);
      pass.draw_procedural(GPU_PRIM_TRIS, 1, 3);
    };
    init_world_pass(world_ps_, DRW_STATE_WRITE_COLOR | DRW_STATE_DEPTH_LESS_EQUAL, false);
    init_world_pass(
        world_env_only_ps_, DRW_STATE_WRITE_COLOR | DRW_STATE_DEPTH_LESS_EQUAL, false);
    init_world_pass(world_capture_ps_, DRW_STATE_WRITE_COLOR | DRW_STATE_DEPTH_LESS_EQUAL, true);
  }

  gtao_ps_.init();
  gtao_ps_.state_set(DRW_STATE_WRITE_COLOR);
  gtao_ps_.shader_set(sh.effect_gtao.get());
  gtao_ps_.bind_ubo(GOO_LIGHT_UBO_SLOT, lights.light_buf());
  gtao_ps_.bind_texture(RBUFS_UTILITY_TEX_SLOT, sh.utility_tx);
  gtao_ps_.bind_texture(
      GOO_DEPTH_TEX_SLOT, &prepass_depth_ptr_, GPUSamplerState::default_sampler());
  gtao_ps_.draw_procedural(GPU_PRIM_TRIS, 1, 3);

  taa_accum_ps_.init();
  taa_accum_ps_.state_set(DRW_STATE_WRITE_COLOR | DRW_STATE_BLEND_ADD_FULL);
  taa_accum_ps_.shader_set(sh.taa_accum.get());
  taa_accum_ps_.bind_texture("sample_tx", &unf_sample_tx_);
  taa_accum_ps_.push_constant("sample_weight", &unf_sample_weight_);
  taa_accum_ps_.draw_procedural(GPU_PRIM_TRIS, 1, 3);

  taa_blend_ps_.init();
  taa_blend_ps_.state_set(DRW_STATE_WRITE_COLOR);
  taa_blend_ps_.shader_set(sh.taa_blend.get());
  taa_blend_ps_.bind_texture("sample_tx", &unf_sample_tx_);
  taa_blend_ps_.bind_texture("history_tx", &unf_history_tx_);
  taa_blend_ps_.push_constant("blend_alpha", &unf_blend_alpha_);
  taa_blend_ps_.draw_procedural(GPU_PRIM_TRIS, 1, 3);

  taa_reproject_ps_.init();
  taa_reproject_ps_.state_set(DRW_STATE_WRITE_COLOR);
  taa_reproject_ps_.shader_set(sh.taa_reproject.get());
  taa_reproject_ps_.bind_texture("sample_tx", &unf_sample_tx_);
  taa_reproject_ps_.bind_texture(
      "history_tx", &unf_history_tx_, GPUSamplerState{GPU_SAMPLER_FILTERING_LINEAR});
  taa_reproject_ps_.bind_texture("depth_tx", &unf_depth_tx_);
  taa_reproject_ps_.push_constant("prev_persmat", &unf_prev_persmat_);
  taa_reproject_ps_.draw_procedural(GPU_PRIM_TRIS, 1, 3);

  film_resolve_ps_.init();
  film_resolve_ps_.state_set(DRW_STATE_WRITE_COLOR);
  film_resolve_ps_.shader_set(sh.film_resolve.get());
  film_resolve_ps_.bind_texture("source_tx", &unf_resolve_tx_);
  film_resolve_ps_.push_constant("overscan_offset", &unf_overscan_offset_);
  film_resolve_ps_.draw_procedural(GPU_PRIM_TRIS, 1, 3);

  film_crop_depth_ps_.init();
  film_crop_depth_ps_.state_set(DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_ALWAYS);
  film_crop_depth_ps_.shader_set(sh.film_crop_depth.get());
  film_crop_depth_ps_.bind_texture("depth_tx", &unf_depth_tx_);
  film_crop_depth_ps_.push_constant("overscan_offset", &unf_overscan_offset_);
  film_crop_depth_ps_.draw_procedural(GPU_PRIM_TRIS, 1, 3);

  bloom.sync();
}

PassMain::Sub &Instance::material_sub_get(const Material *ma)
{
  return *material_subs_.lookup_or_add_cb(ma, [&]() {
    PassMain::Sub &sub = surface_ps_.sub(ma ? ma->id.name + 2 : "Default");
    DRWState state = DRW_STATE_WRITE_COLOR | DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL;
    if (ma && (ma->blend_flag & MA_BL_CULL_BACKFACE) != 0) {
      state |= DRW_STATE_CULL_BACK;
    }
    sub.state_set(state);
    sub.shader_set(ShaderModule::get().surface_flat.get());
    sub.push_constant("world_color", world_color_);
    const float4 color = ma ? float4(ma->r, ma->g, ma->b, 1.0f) : float4(0.8f, 0.8f, 0.8f, 1.0f);
    sub.push_constant("base_color", color);
    return &sub;
  });
}

void Instance::configure_material_sub(PassMain::Sub &sub,
                                      Manager &manager,
                                      GPUMaterial *gpumat,
                                      const Material *ma,
                                      bool is_refract,
                                      bool is_prepass,
                                      bool is_blend,
                                      bool /*is_curves*/)
{
  const Material *mat = ma ? ma : GPU_material_get_material(gpumat);
  sub.material_set(manager, gpumat, false);
  manager.register_layer_attributes(gpumat);
  sub.bind_texture(RBUFS_UTILITY_TEX_SLOT, ShaderModule::get().utility_tx);
  sub.bind_ubo(GOO_LIGHT_UBO_SLOT, lights.light_buf());
  sub.bind_ubo(GOO_SHADOW_UBO_SLOT, lights.shadow_buf());
  if (is_prepass) {
    probes.bind_ubo(sub);
    sub.push_constant("goo_refraction_depth", 0.0f);
  }
  else {
    render_passes.bind_resources(sub);
    probes.bind_resources(sub);
    ssr.bind_write_images(sub);
    sss.bind_write_image(sub);
    sub.push_constant("goo_material_hash", render_passes.sync_material(mat));
    sub.push_constant("goo_refraction_depth", mat ? mat->refract_depth : 0.0f);
  }
  sub.bind_texture(
      GOO_SHADOW_TEX_SLOT, lights.shadow_tx_ptr(), GPUSamplerState::default_sampler());
  sub.bind_texture(
      GOO_SHADOW_ID_TEX_SLOT, lights.shadow_id_tx_ptr(), GPUSamplerState::default_sampler());
  if (is_prepass) {
    sub.bind_texture(GOO_DEPTH_TEX_SLOT, dummy_depth_tx_, GPUSamplerState::default_sampler());
    sub.bind_texture(GOO_HORIZON_TEX_SLOT, dummy_horizon_tx_, GPUSamplerState::default_sampler());
  }
  else {
    sub.bind_texture(GOO_DEPTH_TEX_SLOT, &prepass_depth_ptr_, GPUSamplerState::default_sampler());
    sub.bind_texture(GOO_HORIZON_TEX_SLOT, &gtao_horizon_ptr_, GPUSamplerState::default_sampler());
  }
  if (is_refract) {
    sub.bind_texture(
        GOO_SCENE_COLOR_TEX_SLOT,
        &scene_color_ptr_,
        GPUSamplerState{GPU_SAMPLER_FILTERING_LINEAR | GPU_SAMPLER_FILTERING_MIPMAP});
  }
  else {
    sub.bind_texture(
        GOO_SCENE_COLOR_TEX_SLOT, dummy_color_tx_, GPUSamplerState::default_sampler());
  }
  const int4 light_groups = mat ? int4(mat->light_group_bits[0],
                                       mat->light_group_bits[1],
                                       mat->light_group_bits[2],
                                       mat->light_group_bits[3]) :
                                  int4(0, 0, 0, 1);
  const int4 shadow_groups = mat ? int4(mat->light_group_shadow_bits[0],
                                        mat->light_group_shadow_bits[1],
                                        mat->light_group_shadow_bits[2],
                                        mat->light_group_shadow_bits[3]) :
                                   int4(0, 0, 0, 1);
  int mat_flags = 0;
  if (mat != nullptr) {
    if (mat->blend_method == MA_BM_CLIP) {
      mat_flags |= GOO_MAT_FLAG_ALPHA_CLIP;
    }
    else if (mat->blend_method == MA_BM_HASHED) {
      mat_flags |= GOO_MAT_FLAG_ALPHA_HASHED;
    }
    else if (mat->blend_method == MA_BM_BLEND) {
      mat_flags |= GOO_MAT_FLAG_ALPHA_BLEND;
    }
    if ((mat->check_shadow_id & MA_SHADOW_ID) != 0) {
      mat_flags |= GOO_MAT_FLAG_CHECK_SHADOW_ID;
    }
    if ((mat->blend_flag & MA_BL_SS_REFRACTION) != 0) {
      mat_flags |= GOO_MAT_FLAG_SS_REFRACTION;
    }
    if ((mat->blend_flag & MA_BL_TRANSLUCENCY) != 0) {
      mat_flags |= GOO_MAT_FLAG_SSS_TRANSLUCENCY;
    }
  }
  if (is_refract) {
    mat_flags |= GOO_MAT_FLAG_IS_REFRACT_PASS;
  }
  if (is_blend) {
    mat_flags |= GOO_MAT_FLAG_NO_PASS_WRITE;
  }
  sub.push_constant("goo_light_groups", light_groups);
  sub.push_constant("goo_light_group_shadows", shadow_groups);
  sub.push_constant("goo_alpha_threshold", mat ? mat->alpha_threshold : 0.5f);
  sub.push_constant("goo_material_flags", mat_flags);
}

PassMain::Sub &Instance::gpumat_sub_get(Manager &manager,
                                        GPUMaterial *gpumat,
                                        const Material *ma,
                                        bool is_curves)
{
  return *gpumat_subs_.lookup_or_add_cb(gpumat, [&]() {
    const Material *mat = ma ? ma : GPU_material_get_material(gpumat);
    PassMain::Sub &sub = surface_ps_.sub(mat ? mat->id.name + 2 : "Material");
    DRWState state = DRW_STATE_WRITE_COLOR | DRW_STATE_DEPTH_LESS_EQUAL;
    if (GPU_material_flag_get(gpumat, GPU_MATFLAG_SET_DEPTH)) {
      state |= DRW_STATE_WRITE_DEPTH;
    }
    if (!is_curves && mat && (mat->blend_flag & MA_BL_CULL_BACKFACE) != 0) {
      state |= DRW_STATE_CULL_BACK;
    }
    sub.state_set(state, 1);
    configure_material_sub(sub, manager, gpumat, mat, false, false, false, is_curves);
    return &sub;
  });
}

PassMain::Sub &Instance::refract_sub_get(Manager &manager,
                                         GPUMaterial *gpumat,
                                         const Material *ma,
                                         bool is_curves)
{
  return *refract_subs_.lookup_or_add_cb(gpumat, [&]() {
    const Material *mat = ma ? ma : GPU_material_get_material(gpumat);
    PassMain::Sub &sub = refract_ps_.sub(mat ? mat->id.name + 2 : "Refract");
    DRWState state = DRW_STATE_WRITE_COLOR | DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL;
    if (!is_curves && mat && (mat->blend_flag & MA_BL_CULL_BACKFACE) != 0) {
      state |= DRW_STATE_CULL_BACK;
    }
    sub.state_set(state, 1);
    configure_material_sub(sub, manager, gpumat, mat, true, false, false, is_curves);
    return &sub;
  });
}

PassMain::Sub &Instance::prepass_mat_sub_get(Manager &manager,
                                             GPUMaterial *gpumat,
                                             const Material *ma,
                                             bool is_curves)
{
  return *prepass_mat_subs_.lookup_or_add_cb(gpumat, [&]() {
    const Material *mat = ma ? ma : GPU_material_get_material(gpumat);
    PassMain::Sub &sub = prepass_ps_.sub(mat ? mat->id.name + 2 : "PrepassMat");
    DRWState state = DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL;
    if (!is_curves && mat && (mat->blend_flag & MA_BL_CULL_BACKFACE) != 0) {
      state |= DRW_STATE_CULL_BACK;
    }
    sub.state_set(state, 1);
    configure_material_sub(sub, manager, gpumat, mat, false, true, false, is_curves);
    return &sub;
  });
}

void Instance::sync_curves_object(ObjectRef &ob_ref,
                                  Manager &manager,
                                  ParticleSystem *psys,
                                  ModifierData *md,
                                  ResourceHandleRange handle)
{
  Object *ob = ob_ref.object;
  const bool deferred_compile = use_deferred_compile();
  const bool cast_shadows = (ob->visibility_flag & OB_HIDE_SHADOW) == 0 &&
                            lights.shadows_enabled();

  int mat_nr = CURVES_MATERIAL_NR;
  if (psys != nullptr && psys->part != nullptr) {
    mat_nr = psys->part->omat;
  }
  Material *mat_override = draw_ctx->view_layer ? draw_ctx->view_layer->mat_override : nullptr;
  Material *ma = mat_override ? mat_override : BKE_object_material_get_eval(ob, mat_nr);
  const bool hide_camera = (ob->visibility_flag & OB_HIDE_CAMERA) != 0;

  GPUMaterial *surf_gpumat = materials.curves_surface_get(ma, deferred_compile);
  if (surf_gpumat == nullptr) {
    return;
  }
  manager.extract_object_attributes(handle, ob_ref, surf_gpumat);
  if (GPU_material_flag_get(surf_gpumat, GPU_MATFLAG_SUBSURFACE) && !hide_camera) {
    sss.mark_material_uses_sss();
  }

  auto setup_batch = [&](PassMain::Sub &sub, GPUMaterial *mat_setup) -> gpu::Batch * {
    if (psys != nullptr) {
      return hair_sub_pass_setup(sub, draw_ctx->scene, ob_ref, psys, md, mat_setup);
    }
    const char *unused_err = nullptr;
    return curves_sub_pass_setup(sub, draw_ctx->scene, ob, unused_err, mat_setup);
  };

  if (cast_shadows && (!ma || ma->blend_shadow != MA_BS_NONE)) {
    const bool needs_mat_shadow =
        (ma && ELEM(ma->blend_shadow, MA_BS_CLIP, MA_BS_HASHED)) ||
        GPU_material_flag_get(surf_gpumat, GPU_MATFLAG_SET_DEPTH) ||
        (GPU_material_has_displacement_output(surf_gpumat) &&
         (!ma || ma->displacement_method != MA_DISPLACEMENT_BUMP));
    GPUMaterial *shadow_gpumat = needs_mat_shadow ?
                                     materials.curves_shadow_get(ma, deferred_compile) :
                                     nullptr;
    lights.caster_curves_sync(
        manager, draw_ctx->scene, ob_ref, psys, md, ma, shadow_gpumat, handle, deferred_compile);
  }
  if (hide_camera) {
    return;
  }

  render_passes.sync_object(ob, handle);

  const bool is_refract = GPU_material_flag_get(surf_gpumat, GPU_MATFLAG_REFRACT);
  if (ma && ma->blend_method == MA_BM_BLEND) {
    const float sort_z = math::transform_point(View::default_get().viewmat(),
                                               ob_ref.object_to_world(0).location())
                             .z;
    const bool hide_backface = (ma->blend_flag & MA_BL_HIDE_BACKFACE) != 0;
    if (hide_backface) {
      PassMain::Sub &pre_sub = blend_ps_.sub("BlendCurvesPrepass", sort_z);
      pre_sub.state_set(DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL, 1);
      const bool needs_mat_blend_pre =
          GPU_material_flag_get(surf_gpumat, GPU_MATFLAG_SET_DEPTH) ||
          (GPU_material_has_displacement_output(surf_gpumat) &&
           ma->displacement_method != MA_DISPLACEMENT_BUMP);
      GPUMaterial *pre_gpumat = needs_mat_blend_pre ?
                                    materials.curves_prepass_get(ma, deferred_compile) :
                                    nullptr;
      if (pre_gpumat != nullptr) {
        configure_material_sub(pre_sub, manager, pre_gpumat, ma, false, true, true, true);
      }
      else {
        pre_sub.shader_set(ShaderModule::get().shadow_curves.get());
        probes.bind_ubo(pre_sub);
      }
      gpu::Batch *pre_geom = setup_batch(pre_sub, pre_gpumat);
      if (pre_geom != nullptr) {
        pre_sub.draw(pre_geom, handle);
      }
    }

    PassMain::Sub &col_sub = blend_ps_.sub(ma->id.name + 2, sort_z);
    DRWState col_state = DRW_STATE_WRITE_COLOR | DRW_STATE_BLEND_ALPHA_PREMUL;
    col_state |= hide_backface ? DRW_STATE_DEPTH_EQUAL : DRW_STATE_DEPTH_LESS_EQUAL;
    col_sub.state_set(col_state, 1);
    configure_material_sub(col_sub, manager, surf_gpumat, ma, is_refract, false, true, true);
    gpu::Batch *col_geom = setup_batch(col_sub, surf_gpumat);
    if (col_geom != nullptr) {
      col_sub.draw(col_geom, handle);
    }
    has_blend_draws_ = true;
    has_blend_refract_draws_ |= is_refract;
  }
  else {
    if (!is_refract) {
      const bool needs_mat_prepass =
          (ma && ELEM(ma->blend_method, MA_BM_CLIP, MA_BM_HASHED)) ||
          GPU_material_flag_get(surf_gpumat, GPU_MATFLAG_SET_DEPTH) ||
          (GPU_material_has_displacement_output(surf_gpumat) &&
           (!ma || ma->displacement_method != MA_DISPLACEMENT_BUMP));
      if (needs_mat_prepass) {
        GPUMaterial *pre_gpumat = materials.curves_prepass_get(ma, deferred_compile);
        if (pre_gpumat != nullptr) {
          PassMain::Sub &pre_parent = prepass_mat_sub_get(manager, pre_gpumat, ma, true);
          PassMain::Sub &pre_call = pre_parent.sub("PrepassCurvesMat");
          gpu::Batch *pre_geom = setup_batch(pre_call, pre_gpumat);
          if (pre_geom != nullptr) {
            pre_call.draw(pre_geom, handle);
          }
        }
        else {
          PassMain::Sub &pre_call = prepass_curves_sub_->sub("PrepassCurvesFallback");
          gpu::Batch *pre_geom = setup_batch(pre_call, nullptr);
          if (pre_geom != nullptr) {
            pre_call.draw(pre_geom, handle);
          }
        }
      }
      else {
        PassMain::Sub &pre_call = prepass_curves_sub_->sub("PrepassCurves");
        gpu::Batch *pre_geom = setup_batch(pre_call, nullptr);
        if (pre_geom != nullptr) {
          pre_call.draw(pre_geom, handle);
        }
      }
    }

    PassMain::Sub &surf_parent = is_refract ? refract_sub_get(manager, surf_gpumat, ma, true) :
                                              gpumat_sub_get(manager, surf_gpumat, ma, true);
    PassMain::Sub &surf_call = surf_parent.sub("CurvesSurf");
    gpu::Batch *surf_geom = setup_batch(surf_call, surf_gpumat);
    if (surf_geom != nullptr) {
      surf_call.draw(surf_geom, handle);
    }
    motion_blur.sync_curves(ob_ref, draw_ctx->scene, psys, md, handle);
    has_refract_draws_ |= is_refract;
  }
}

void Instance::object_sync(ObjectRef &ob_ref, Manager &manager)
{
  Object *ob = ob_ref.object;
  if (ob->type == OB_LAMP) {
    if (use_scene_lights_ && (DRW_object_visibility_in_active_context(ob) & OB_VISIBLE_SELF) != 0) {
      lights.light_sync(ob, View::default_get());
    }
    return;
  }
  if (ob->type == OB_LIGHTPROBE) {
    if (DRW_object_visibility_in_active_context(ob) & OB_VISIBLE_SELF) {
      probes.probe_sync(ob);
    }
    return;
  }

  const int visibility = DRW_object_visibility_in_active_context(ob);
  const bool partsys_visible = use_strand_ && (ob->type == OB_MESH) &&
                               (visibility & OB_VISIBLE_PARTICLES) != 0 &&
                               (ob != draw_ctx->object_edit);
  if (partsys_visible) {
    const bool is_viewport = !is_image_render_ && !is_viewport_image_render_;
    for (ModifierData &md : ob->modifiers) {
      if (md.type != eModifierType_ParticleSystem) {
        continue;
      }
      ParticleSystem *psys = reinterpret_cast<ParticleSystemModifierData *>(&md)->psys;
      if (psys == nullptr || psys->part == nullptr) {
        continue;
      }
      const ParticleSettings *part = psys->part;
      const int draw_as = (part->draw_as == PART_DRAW_REND || !is_viewport) ? part->ren_as :
                                                                             part->draw_as;
      if (draw_as != PART_DRAW_PATH || !DRW_object_is_visible_psys_in_active_context(ob, psys)) {
        continue;
      }
      ResourceHandleRange psys_handle = manager.resource_handle_for_psys(ob_ref,
                                                                         ob_ref.object_to_world());
      sync_curves_object(ob_ref, manager, psys, &md, psys_handle);
    }
  }

  if (!DRW_object_is_renderable(ob) || (visibility & OB_VISIBLE_SELF) == 0) {
    return;
  }

  if (ob->type == OB_CURVES) {
    if (!use_strand_) {
      return;
    }
    ResourceHandleRange handle = manager.unique_handle(ob_ref);
    sync_curves_object(ob_ref, manager, nullptr, nullptr, handle);
    return;
  }

  if (ob->type != OB_MESH || !use_solid_) {
    return;
  }
  if (!is_image_render_ && !is_viewport_image_render_ && draw_ctx->v3d != nullptr &&
      draw_ctx->v3d->shading.type == OB_MATERIAL && ob->dt < OB_SOLID)
  {
    return;
  }

  ResourceHandleRange handle = manager.unique_handle(ob_ref);
  const bool hide_camera = (ob->visibility_flag & OB_HIDE_CAMERA) != 0;
  if (!hide_camera) {
    render_passes.sync_object(ob, handle);
  }

  const bool cast_shadows = (ob->visibility_flag & OB_HIDE_SHADOW) == 0 &&
                            lights.shadows_enabled();

  /* Node-tree materials. */
  const bool deferred_compile = use_deferred_compile();
  Material *mat_override = draw_ctx->view_layer ? draw_ctx->view_layer->mat_override : nullptr;
  const int mat_count = BKE_object_material_used_with_fallback_eval(*ob);
  Vector<GPUMaterial *> gpumats(mat_count, nullptr);
  bool all_ready = true;
  for (int i = 0; i < mat_count; i++) {
    Material *ma = mat_override ? mat_override : BKE_object_material_get_eval(ob, i + 1);
    gpumats[i] = materials.surface_get(ma, deferred_compile);
    all_ready &= gpumats[i] != nullptr;
  }

  if (all_ready) {
    manager.extract_object_attributes(handle, ob_ref, gpumats);
    Span<gpu::Batch *> geoms = DRW_cache_mesh_surface_shaded_get(
        ob, Span<const GPUMaterial *>(const_cast<const GPUMaterial **>(gpumats.data()), mat_count));
    const float sort_z = math::transform_point(View::default_get().viewmat(),
                                               ob_ref.object_to_world(0).location())
                             .z;

    for (int i : geoms.index_range()) {
      if (geoms[i] == nullptr || i >= gpumats.size()) {
        continue;
      }
      Material *ma = mat_override ? mat_override : BKE_object_material_get_eval(ob, i + 1);
      GPUMaterial *gpumat = gpumats[i];
      if (!hide_camera && GPU_material_has_volume_output(gpumat)) {
        GPUMaterial *vol_gpumat = materials.object_volume_get(ma, deferred_compile);
        if (vol_gpumat != nullptr) {
          volume.object_sync(manager, probes, ob, handle, geoms[i], vol_gpumat, deferred_compile);
        }
      }
      if (!GPU_material_has_surface_output(gpumat)) {
        continue;
      }
      if (!hide_camera && GPU_material_flag_get(gpumat, GPU_MATFLAG_SUBSURFACE)) {
        sss.mark_material_uses_sss();
      }
      const bool is_refract = GPU_material_flag_get(gpumat, GPU_MATFLAG_REFRACT);
      const bool cull_back = ma && (ma->blend_flag & MA_BL_CULL_BACKFACE) != 0;

      if (cast_shadows && (!ma || ma->blend_shadow != MA_BS_NONE)) {
        const bool needs_mat_shadow =
            (ma && ELEM(ma->blend_shadow, MA_BS_CLIP, MA_BS_HASHED)) ||
            GPU_material_flag_get(gpumat, GPU_MATFLAG_SET_DEPTH) ||
            (GPU_material_has_displacement_output(gpumat) &&
             (!ma || ma->displacement_method != MA_DISPLACEMENT_BUMP));
        GPUMaterial *shadow_gpumat = needs_mat_shadow ?
                                         materials.shadow_get(ma, deferred_compile) :
                                         nullptr;
        lights.caster_slot_sync(
            manager, geoms[i], ma, shadow_gpumat, handle, deferred_compile);
      }

      if (hide_camera) {
        continue;
      }

      if (ma && ma->blend_method == MA_BM_BLEND) {
        const bool hide_backface = (ma->blend_flag & MA_BL_HIDE_BACKFACE) != 0;
        if (hide_backface) {
          PassMain::Sub &pre_sub = blend_ps_.sub("BlendPrepass", sort_z);
          DRWState pre_state = DRW_STATE_WRITE_DEPTH | DRW_STATE_DEPTH_LESS_EQUAL;
          if (cull_back) {
            pre_state |= DRW_STATE_CULL_BACK;
          }
          pre_sub.state_set(pre_state, 1);
          const bool needs_mat_blend_pre =
              GPU_material_flag_get(gpumat, GPU_MATFLAG_SET_DEPTH) ||
              (GPU_material_has_displacement_output(gpumat) &&
               ma->displacement_method != MA_DISPLACEMENT_BUMP);
          GPUMaterial *pre_gpumat = needs_mat_blend_pre ?
                                        materials.prepass_get(ma, deferred_compile) :
                                        nullptr;
          if (pre_gpumat != nullptr) {
            configure_material_sub(pre_sub, manager, pre_gpumat, ma, false, true, true, false);
          }
          else {
            pre_sub.shader_set(ShaderModule::get().shadow_mesh.get());
            probes.bind_ubo(pre_sub);
          }
          pre_sub.draw(geoms[i], handle);
        }

        PassMain::Sub &col_sub = blend_ps_.sub(ma->id.name + 2, sort_z);
        DRWState col_state = DRW_STATE_WRITE_COLOR | DRW_STATE_BLEND_ALPHA_PREMUL;
        col_state |= hide_backface ? DRW_STATE_DEPTH_EQUAL : DRW_STATE_DEPTH_LESS_EQUAL;
        if (cull_back) {
          col_state |= DRW_STATE_CULL_BACK;
        }
        col_sub.state_set(col_state, 1);
        configure_material_sub(col_sub, manager, gpumat, ma, is_refract, false, true, false);
        col_sub.draw(geoms[i], handle);
        has_blend_draws_ = true;
        has_blend_refract_draws_ |= is_refract;
      }
      else {
        if (!is_refract) {
          const bool needs_mat_prepass =
              (ma && ELEM(ma->blend_method, MA_BM_CLIP, MA_BM_HASHED)) ||
              GPU_material_flag_get(gpumat, GPU_MATFLAG_SET_DEPTH) ||
              (GPU_material_has_displacement_output(gpumat) &&
               (!ma || ma->displacement_method != MA_DISPLACEMENT_BUMP));
          if (needs_mat_prepass) {
            GPUMaterial *prepass_gpumat = materials.prepass_get(ma, deferred_compile);
            if (prepass_gpumat != nullptr) {
              prepass_mat_sub_get(manager, prepass_gpumat, ma, false).draw(geoms[i], handle);
            }
            else {
              (cull_back ? prepass_cull_sub_ : prepass_nocull_sub_)->draw(geoms[i], handle);
            }
          }
          else {
            (cull_back ? prepass_cull_sub_ : prepass_nocull_sub_)->draw(geoms[i], handle);
          }
        }

        if (is_refract) {
          refract_sub_get(manager, gpumat, ma, false).draw(geoms[i], handle);
          has_refract_draws_ = true;
        }
        else {
          gpumat_sub_get(manager, gpumat, ma, false).draw(geoms[i], handle);
        }
        motion_blur.sync_object(ob_ref, handle, geoms[i], cull_back);
      }
    }
    return;
  }

  /* Fallback while shaders compile (or on compile failure): flat shading. */
  gpu::Batch *geom = DRW_cache_mesh_surface_get(ob);
  if (geom == nullptr) {
    return;
  }
  const Material *ma = mat_override ? mat_override : BKE_object_material_get_eval(ob, 1);
  if (cast_shadows && (!ma || ma->blend_shadow != MA_BS_NONE)) {
    lights.caster_slot_sync(manager, geom, ma, nullptr, handle, deferred_compile);
  }
  if (hide_camera) {
    return;
  }
  const bool cull_back = ma && (ma->blend_flag & MA_BL_CULL_BACKFACE) != 0;
  (cull_back ? prepass_cull_sub_ : prepass_nocull_sub_)->draw(geom, handle);
  material_sub_get(ma).draw(geom, handle);
  motion_blur.sync_object(ob_ref, handle, geom, cull_back);
}

void Instance::end_sync()
{
  lights.end_sync();
  probes.end_sync();
  sss.end_sync(render_extent_);
  motion_blur.end_sync();
  probes.set_sss_active(sss.enabled());
  render_passes.end_sync();

  if (materials.queued_count > 0 && use_deferred_compile()) {
    /* Keep redrawing until all materials are compiled. */
    DRW_viewport_request_redraw();
  }
}

LightCache *Instance::bake_light_cache(Manager &manager,
                                       const LightCache *prev_cache,
                                       bool bake_volumes)
{
  lights.set_sample_params(0, float2(0.0f), false);
  lights.render_shadows(manager, 0, float2(0.0f));
  prepass_depth_ptr_ = dummy_depth_tx_;
  gtao_horizon_ptr_ = dummy_horizon_tx_;
  scene_color_ptr_ = dummy_color_tx_;
  probes.set_sss_active(false);
  probes.capture_for_bake(manager,
                          has_world_shader_ ? &world_capture_ps_ : nullptr,
                          prepass_ps_,
                          surface_ps_,
                          blend_ps_,
                          has_blend_draws_,
                          has_world_shader_,
                          use_sky_,
                          world_color_,
                          bake_volumes);
  return probes.readback_to_lightcache(prev_cache, !bake_volumes);
}

void Instance::render_single_sample(Manager &manager,
                                    View &sample_view,
                                    gpu::Texture *dst_color,
                                    gpu::Texture *dst_depth,
                                    int sample_index,
                                    int total_samples,
                                    const float4x4 &prev_persmat,
                                    const float4x4 &next_persmat,
                                    bool gtao_active,
                                    bool ssr_active,
                                    bool need_scene_color)
{
  const float2 sample_rand = sampling_.temporal_rand_get(sample_index);
  lights.set_sample_params(sample_index, sample_rand, film_transparent_);
  if (lights.needs_per_sample_shadows() && sample_index > 0) {
    lights.render_shadows(manager, sample_index, sample_rand);
  }

  prepass_depth_ptr_ = dummy_depth_tx_;
  gtao_horizon_ptr_ = dummy_horizon_tx_;
  scene_color_ptr_ = dummy_color_tx_;
  probes.set_sss_active(false);
  probes.capture_planar_probes(manager,
                               sample_view,
                               render_extent_,
                               has_world_shader_ ? &world_capture_ps_ : nullptr,
                               prepass_ps_,
                               surface_ps_,
                               blend_ps_,
                               has_blend_draws_,
                               has_world_shader_,
                               use_sky_);
  probes.set_sss_active(sss.enabled());
  prepass_depth_ptr_ = prepass_depth_tx_;
  scene_color_ptr_ = need_scene_color ? scene_color_tx_.gpu_texture() :
                                        dummy_color_tx_.gpu_texture();

  prepass_fb_.ensure(GPU_ATTACHMENT_TEXTURE(prepass_depth_tx_));
  prepass_fb_.bind();
  GPU_framebuffer_clear_depth(prepass_fb_, 1.0f);
  manager.submit(prepass_ps_, sample_view);

  if (gtao_active) {
    gtao_horizon_ptr_ = gtao_horizon_tx_;
    gtao_fb_.ensure(GPU_ATTACHMENT_NONE, GPU_ATTACHMENT_TEXTURE(gtao_horizon_tx_));
    gtao_fb_.bind();
    manager.submit(gtao_ps_, sample_view);
  }
  else {
    gtao_horizon_ptr_ = dummy_horizon_tx_;
  }

  GPU_texture_copy(dst_depth, prepass_depth_tx_);
  render_passes.clear_sample_buffers();
  ssr.clear_gbuffer(ssr_active);
  sss.clear_gbuffer();

  main_fb_.ensure(GPU_ATTACHMENT_TEXTURE(dst_depth), GPU_ATTACHMENT_TEXTURE(dst_color));
  main_fb_.bind();
  const float bg_alpha = film_transparent_ ? 0.0f : probes.probe_block().lookdev_params.x;
  const double4 clear_col = double4(double(world_color_.x * bg_alpha),
                                    double(world_color_.y * bg_alpha),
                                    double(world_color_.z * bg_alpha),
                                    double(bg_alpha));
  GPU_framebuffer_clear_color(main_fb_, clear_col);
  manager.submit(surface_ps_, sample_view);

  if (has_world_shader_ && use_sky_) {
    if (!film_transparent_) {
      manager.submit(world_ps_, sample_view);
    }
    else if (render_passes.world_pass_needed()) {
      world_env_dummy_tx_.acquire_2d(render_extent_,
                                     gpu::TextureFormat::SFLOAT_16_16_16_16,
                                     GPU_TEXTURE_USAGE_ATTACHMENT);
      world_env_fb_.ensure(GPU_ATTACHMENT_TEXTURE(dst_depth),
                           GPU_ATTACHMENT_TEXTURE(world_env_dummy_tx_));
      world_env_fb_.bind();
      manager.submit(world_env_only_ps_, sample_view);
      world_env_dummy_tx_.release();
    }
  }

  sss.resolve(manager, sample_view, dst_depth, dst_color, sample_index, render_extent_);

  if (ssr_active || need_scene_color) {
    ssr.build_color_pyramid(manager, dst_color, scene_color_tx_, render_extent_);
  }
  if (ssr_active) {
    ssr.trace_and_resolve(manager,
                          sample_view,
                          prepass_depth_tx_,
                          scene_color_tx_,
                          dst_color,
                          probes,
                          render_extent_);
    if (has_refract_draws_ || has_blend_refract_draws_) {
      ssr.build_color_pyramid(manager, dst_color, scene_color_tx_, render_extent_);
    }
  }
  if (has_refract_draws_) {
    main_fb_.bind();
    manager.submit(refract_ps_, sample_view);
  }
  volume.render(manager, sample_view, dst_depth, dst_color, sample_index, render_extent_);
  if (has_blend_draws_) {
    main_fb_.bind();
    manager.submit(blend_ps_, sample_view);
  }

  motion_blur.render(manager,
                     sample_view,
                     prev_persmat,
                     next_persmat,
                     dst_depth,
                     dst_color,
                     sample_index,
                     render_extent_);
  dof.render(manager, sample_view, dst_depth, dst_color, sample_index, total_samples, render_extent_);
}

void Instance::draw_to(Manager &manager, View &view, gpu::Texture *color, gpu::Texture *depth)
{
  const Scene *scene = draw_ctx->scene;
  const bool ssr_active = probes.ssr_enabled();
  const int2 color_extent = int2(GPU_texture_width(color), GPU_texture_height(color));
  if (color_extent != output_extent_) {
    compute_extents(scene, color_extent);
    bloom.init(scene, render_extent_);
    bloom.sync();
    ssr.init_buffers(render_extent_, ssr_active, probes, lights);
    sss.end_sync(render_extent_);
  }

  const float2 init_rand = sampling_.temporal_rand_get(0);
  lights.set_sample_params(0, init_rand, film_transparent_);
  lights.render_shadows(manager, 0, init_rand);

  const float4x4 base_viewmat = view.viewmat();
  const float4x4 base_overscan_winmat = overscan_winmat(view.winmat());
  const float4x4 base_persmat = base_overscan_winmat * base_viewmat;
  const float filter_size = scene ? scene->r.gauss : 1.5f;

  const bool gtao_active = lights.gtao_pass_needed();
  const bool need_scene_color = ssr_active || has_refract_draws_ || has_blend_refract_draws_;

  Object *v3d_cam = (draw_ctx->v3d && draw_ctx->rv3d && draw_ctx->rv3d->persp == RV3D_CAMOB) ?
                       draw_ctx->v3d->camera :
                       nullptr;
  const Object *cam_ob = camera_ob_ ?
                             camera_ob_ :
                             ((v3d_cam && draw_ctx->depsgraph) ?
                                  DEG_get_evaluated(draw_ctx->depsgraph, v3d_cam) :
                                  v3d_cam);
  dof.sync(scene, cam_ob, render_extent_, base_overscan_winmat);

  prepass_depth_tx_.acquire_2d(render_extent_,
                               gpu::TextureFormat::SFLOAT_32_DEPTH,
                               GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT);
  prepass_depth_tx_.clear(float4(1.0f));
  prepass_depth_ptr_ = prepass_depth_tx_;

  sample_depth_tx_.acquire_2d(render_extent_,
                              gpu::TextureFormat::SFLOAT_32_DEPTH,
                              GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT);
  sample_color_tx_.acquire_2d(render_extent_,
                              gpu::TextureFormat::SFLOAT_16_16_16_16,
                              GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_SHADER_WRITE |
                                  GPU_TEXTURE_USAGE_ATTACHMENT);

  render_passes.acquire_buffers(output_extent_, render_extent_);

  if (gtao_active) {
    gtao_horizon_tx_.acquire_2d(render_extent_,
                                gpu::TextureFormat::UNORM_8_8_8_8,
                                GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT);
  }
  if (need_scene_color) {
    const int color_mips = SsrModule::safe_mip_count(render_extent_, GOO_COLOR_MIPS);
    if (scene_color_tx_.ensure_2d(
            gpu::TextureFormat::SFLOAT_16_16_16_16,
            render_extent_,
            GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_SHADER_WRITE |
                GPU_TEXTURE_USAGE_ATTACHMENT,
            nullptr,
            color_mips))
    {
      scene_color_tx_.ensure_mip_views();
      GPU_texture_mipmap_mode(scene_color_tx_, true, true);
    }
    else {
      scene_color_tx_.ensure_mip_views();
    }
    scene_color_ptr_ = scene_color_tx_;
  }
  else {
    scene_color_tx_.free();
    scene_color_ptr_ = dummy_color_tx_;
  }

  bool has_taa_accum = false;
  gpu::Texture *resolved_tx = sample_color_tx_;
  gpu::Texture *crop_depth_src = nullptr;

  if (is_image_render_ || is_viewport_image_render_) {
    prepass_depth_ptr_ = dummy_depth_tx_;
    gtao_horizon_ptr_ = dummy_horizon_tx_;
    scene_color_ptr_ = dummy_color_tx_;
    probes.set_sss_active(false);
    probes.capture_world_and_static_probes(manager,
                                           has_world_shader_ ? &world_capture_ps_ : nullptr,
                                           prepass_ps_,
                                           surface_ps_,
                                           blend_ps_,
                                           has_blend_draws_,
                                           has_world_shader_,
                                           use_sky_,
                                           world_color_,
                                           true);
    probes.set_sss_active(sss.enabled());
    prepass_depth_ptr_ = prepass_depth_tx_;
    scene_color_ptr_ = need_scene_color ? scene_color_tx_.gpu_texture() :
                                          dummy_color_tx_.gpu_texture();

    int total_samples = 1;
    if (scene != nullptr) {
      if (is_image_render_) {
        const uint vl_samples = draw_ctx->view_layer ? draw_ctx->view_layer->samples : 0u;
        total_samples = (vl_samples > 0u) ? int(vl_samples) : scene->eevee.taa_render_samples;
      }
      else {
        total_samples = scene->eevee.taa_samples;
        if (total_samples <= 0) {
          total_samples = 64;
        }
      }
    }
    if (sample_override_ > 0) {
      total_samples = sample_override_;
    }
    total_samples = std::max(1, total_samples);

    if (total_samples == 1) {
      const float2 jitter = (sample_step_offset_ > 0) ?
                                sampling_.pixel_jitter_get(sample_step_offset_, filter_size) :
                                float2(0.0f);
      const float4x4 sample_winmat = Sampling::jittered_winmat(
          base_overscan_winmat, render_extent_, jitter);
      const float4x4 prev_persmat = motion_blur.enabled() ?
                                        (Sampling::jittered_winmat(
                                             overscan_winmat(motion_blur.prev_winmat()),
                                             render_extent_,
                                             jitter) *
                                         motion_blur.prev_viewmat()) :
                                        base_persmat;
      const float4x4 next_persmat = motion_blur.enabled() ?
                                        (Sampling::jittered_winmat(
                                             overscan_winmat(motion_blur.next_winmat()),
                                             render_extent_,
                                             jitter) *
                                         motion_blur.next_viewmat()) :
                                        base_persmat;
      sample_view_.sync(base_viewmat, sample_winmat);
      render_single_sample(manager,
                           sample_view_,
                           sample_color_tx_,
                           sample_depth_tx_,
                           sample_step_offset_,
                           1,
                           prev_persmat,
                           next_persmat,
                           gtao_active,
                           ssr_active,
                           need_scene_color);
      render_passes.accumulate_sample(
          manager, sample_view_, sample_depth_tx_, 0, 1, overscan_px_);
      resolved_tx = sample_color_tx_;
      GPU_flush();
    }
    else {
      taa_accum_tx_.acquire_2d(render_extent_,
                               gpu::TextureFormat::SFLOAT_32_32_32_32,
                               GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT);
      has_taa_accum = true;
      taa_accum_fb_.ensure(GPU_ATTACHMENT_NONE, GPU_ATTACHMENT_TEXTURE(taa_accum_tx_));
      taa_accum_fb_.bind();
      GPU_framebuffer_clear_color(taa_accum_fb_, double4(0.0));

      unf_sample_weight_ = 1.0f / float(total_samples);
      unf_sample_tx_ = sample_color_tx_;

      for (int s = 0; s < total_samples; s++) {
        if (render_engine_ != nullptr && RE_engine_test_break(render_engine_)) {
          break;
        }
        const int eff_idx = sample_step_offset_ + s;
        const float2 jitter = sampling_.pixel_jitter_get(eff_idx, filter_size);
        float4x4 sample_viewmat = base_viewmat;
        float4x4 sample_winmat = Sampling::jittered_winmat(
            base_overscan_winmat, render_extent_, jitter);
        dof.jitter_camera(eff_idx, total_samples, sample_viewmat, sample_winmat);
        sample_view_.sync(sample_viewmat, sample_winmat);

        float4x4 prev_persmat = base_persmat;
        float4x4 next_persmat = base_persmat;
        if (motion_blur.enabled()) {
          float4x4 prev_vm = motion_blur.prev_viewmat();
          float4x4 prev_wm = Sampling::jittered_winmat(
              overscan_winmat(motion_blur.prev_winmat()), render_extent_, jitter);
          dof.jitter_camera(eff_idx, total_samples, prev_vm, prev_wm);
          prev_persmat = prev_wm * prev_vm;

          float4x4 next_vm = motion_blur.next_viewmat();
          float4x4 next_wm = Sampling::jittered_winmat(
              overscan_winmat(motion_blur.next_winmat()), render_extent_, jitter);
          dof.jitter_camera(eff_idx, total_samples, next_vm, next_wm);
          next_persmat = next_wm * next_vm;
        }

        render_single_sample(manager,
                             sample_view_,
                             sample_color_tx_,
                             sample_depth_tx_,
                             eff_idx,
                             total_samples,
                             prev_persmat,
                             next_persmat,
                             gtao_active,
                             ssr_active,
                             need_scene_color);
        taa_accum_fb_.bind();
        manager.submit(taa_accum_ps_, sample_view_);
        render_passes.accumulate_sample(
            manager, sample_view_, sample_depth_tx_, s, total_samples, overscan_px_);
        GPU_flush();
      }
      resolved_tx = taa_accum_tx_;
    }
  }
  else {
    const uint64_t deg_count = draw_ctx->depsgraph ? DEG_get_update_count(draw_ctx->depsgraph) : 0;
    bool scene_updated = assign_if_different(depsgraph_last_update_, deg_count);
    if (materials.queued_count > 0 || prev_queued_count_ > 0 || probes.ssr_state_changed()) {
      scene_updated = true;
    }
    prev_queued_count_ = materials.queued_count;

    const int vp_pass = draw_ctx->v3d ? int(draw_ctx->v3d->shading.render_pass) : 0;
    if (assign_if_different(prev_viewport_render_pass_, vp_pass)) {
      scene_updated = true;
      taa_history_valid_ = false;
    }

    if (prev_render_extent_ != render_extent_ || prev_film_transparent_ != film_transparent_ ||
        prev_gtao_params_ != lights.gtao_params())
    {
      scene_updated = true;
      taa_history_valid_ = false;
    }

    prepass_depth_ptr_ = dummy_depth_tx_;
    gtao_horizon_ptr_ = dummy_horizon_tx_;
    scene_color_ptr_ = dummy_color_tx_;
    probes.set_sss_active(false);
    probes.capture_world_and_static_probes(manager,
                                           has_world_shader_ ? &world_capture_ps_ : nullptr,
                                           prepass_ps_,
                                           surface_ps_,
                                           blend_ps_,
                                           has_blend_draws_,
                                           has_world_shader_,
                                           use_sky_,
                                           world_color_,
                                           scene_updated);
    probes.set_sss_active(sss.enabled());
    prepass_depth_ptr_ = prepass_depth_tx_;
    scene_color_ptr_ = need_scene_color ? scene_color_tx_.gpu_texture() :
                                          dummy_color_tx_.gpu_texture();

    const bool view_changed = (base_viewmat != prev_viewmat_) ||
                              (base_overscan_winmat != prev_winmat_);
    const int target_samples = scene ? std::max(0, scene->eevee.taa_samples) : 16;
    const bool is_playback = draw_ctx->is_playback();

    if (target_samples == 1) {
      sample_view_.sync(base_viewmat, base_overscan_winmat);
      render_single_sample(manager,
                           sample_view_,
                           sample_color_tx_,
                           sample_depth_tx_,
                           0,
                           1,
                           base_persmat,
                           base_persmat,
                           gtao_active,
                           ssr_active,
                           need_scene_color);
      render_passes.accumulate_sample(
          manager, sample_view_, sample_depth_tx_, 0, 1, overscan_px_);
      resolved_tx = sample_color_tx_;
      taa_history_valid_ = false;
      taa_sample_index_ = 0;
      taa_history_tx_[0].free();
      taa_history_tx_[1].free();
      taa_history_depth_tx_.free();
    }
    else {
      for (int h = 0; h < 2; h++) {
        if (taa_history_tx_[h].ensure_2d(
                gpu::TextureFormat::SFLOAT_16_16_16_16,
                render_extent_,
                GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT))
        {
          taa_history_valid_ = false;
        }
      }
      if (taa_history_depth_tx_.ensure_2d(
              gpu::TextureFormat::SFLOAT_32_DEPTH,
              render_extent_,
              GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT))
      {
        taa_history_valid_ = false;
      }

      if (scene_updated || !taa_history_valid_ || is_playback) {
        taa_sample_index_ = 0;
      }
      else if (view_changed) {
        taa_sample_index_ = 0;
      }

      const bool converged = !scene_updated && !view_changed && taa_history_valid_ &&
                             !is_playback && target_samples > 0 &&
                             taa_sample_index_ >= target_samples;
      if (converged) {
        resolved_tx = taa_history_tx_[taa_history_idx_];
        crop_depth_src = taa_history_depth_tx_;
      }
      else {
        const float2 jitter = sampling_.pixel_jitter_get(taa_sample_index_, filter_size);
        const int dof_total = (target_samples > 0) ? target_samples : 16;
        float4x4 vp_viewmat = base_viewmat;
        float4x4 vp_winmat = Sampling::jittered_winmat(
            base_overscan_winmat, render_extent_, jitter);
        dof.jitter_camera(taa_sample_index_, dof_total, vp_viewmat, vp_winmat);
        sample_view_.sync(vp_viewmat, vp_winmat);
        render_single_sample(manager,
                             sample_view_,
                             sample_color_tx_,
                             sample_depth_tx_,
                             taa_sample_index_,
                             dof_total,
                             base_persmat,
                             base_persmat,
                             gtao_active,
                             ssr_active,
                             need_scene_color);
        GPU_texture_copy(taa_history_depth_tx_, sample_depth_tx_);

        const bool use_reproj = view_changed && !scene_updated && taa_history_valid_ &&
                                scene != nullptr &&
                                (scene->eevee.flag & SCE_EEVEE_TAA_REPROJECTION) != 0;
        render_passes.accumulate_sample(manager,
                                        sample_view_,
                                        sample_depth_tx_,
                                        use_reproj ? 0 : taa_sample_index_,
                                        1,
                                        overscan_px_,
                                        !use_reproj);

        if (use_reproj) {
          const int next_idx = 1 - taa_history_idx_;
          unf_sample_tx_ = sample_color_tx_;
          unf_history_tx_ = taa_history_tx_[taa_history_idx_];
          unf_depth_tx_ = sample_depth_tx_;
          unf_prev_persmat_ = prev_persmat_;
          taa_accum_fb_.ensure(GPU_ATTACHMENT_NONE,
                               GPU_ATTACHMENT_TEXTURE(taa_history_tx_[next_idx]));
          taa_accum_fb_.bind();
          manager.submit(taa_reproject_ps_, sample_view_);
          taa_history_idx_ = next_idx;
          taa_sample_index_ = 1;
        }
        else if (taa_sample_index_ == 0) {
          GPU_texture_copy(taa_history_tx_[taa_history_idx_], sample_color_tx_);
          taa_sample_index_ = 1;
        }
        else {
          const int next_idx = 1 - taa_history_idx_;
          unf_sample_tx_ = sample_color_tx_;
          unf_history_tx_ = taa_history_tx_[taa_history_idx_];
          unf_blend_alpha_ = 1.0f / float(taa_sample_index_ + 1);
          taa_accum_fb_.ensure(GPU_ATTACHMENT_NONE,
                               GPU_ATTACHMENT_TEXTURE(taa_history_tx_[next_idx]));
          taa_accum_fb_.bind();
          manager.submit(taa_blend_ps_, sample_view_);
          taa_history_idx_ = next_idx;
          taa_sample_index_++;
        }

        taa_history_valid_ = true;
        resolved_tx = taa_history_tx_[taa_history_idx_];

        if ((target_samples == 0 || taa_sample_index_ < target_samples) && !is_playback) {
          DRW_viewport_request_redraw();
        }
      }
    }

    prev_viewmat_ = base_viewmat;
    prev_winmat_ = base_overscan_winmat;
    prev_persmat_ = base_persmat;
    prev_render_extent_ = render_extent_;
    prev_film_transparent_ = film_transparent_;
    prev_gtao_params_ = lights.gtao_params();
  }

  render_passes.finalize_passes(manager);

  bool has_bloom_out = false;
  bool has_bloom_only = false;
  gpu::Texture *final_tx = resolved_tx;
  const bool need_bloom_combined = !render_passes.is_display_override() && bloom.enabled();
  const bool need_bloom_pass = render_passes.bloom_pass_enabled() && bloom.enabled();
  if (need_bloom_combined || need_bloom_pass) {
    gpu::FrameBuffer *combined_fb_ptr = nullptr;
    if (need_bloom_combined) {
      bloom_out_tx_.acquire_2d(render_extent_,
                               gpu::TextureFormat::SFLOAT_16_16_16_16,
                               GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT);
      has_bloom_out = true;
      bloom_out_fb_.ensure(GPU_ATTACHMENT_NONE, GPU_ATTACHMENT_TEXTURE(bloom_out_tx_));
      combined_fb_ptr = bloom_out_fb_;
      final_tx = bloom_out_tx_;
    }
    gpu::FrameBuffer *bloom_only_fb_ptr = nullptr;
    if (need_bloom_pass) {
      bloom_only_tx_.acquire_2d(render_extent_,
                                gpu::TextureFormat::SFLOAT_16_16_16_16,
                                GPU_TEXTURE_USAGE_SHADER_READ | GPU_TEXTURE_USAGE_ATTACHMENT);
      has_bloom_only = true;
      bloom_only_fb_.ensure(GPU_ATTACHMENT_NONE, GPU_ATTACHMENT_TEXTURE(bloom_only_tx_));
      bloom_only_fb_ptr = bloom_only_fb_;
    }
    bloom.render(manager, sample_view_, resolved_tx, combined_fb_ptr, bloom_only_fb_ptr);
    if (has_bloom_only) {
      unf_resolve_tx_ = bloom_only_tx_;
      unf_overscan_offset_ = int2(overscan_px_);
      render_passes.bloom_pass_fb().bind();
      manager.submit(film_resolve_ps_, view);
    }
  }

  if (render_passes.is_bloom_display()) {
    unf_resolve_tx_ = render_passes.bloom_pass_tx();
    unf_overscan_offset_ = int2(0);
    output_fb_.ensure(GPU_ATTACHMENT_NONE, GPU_ATTACHMENT_TEXTURE(color));
    output_fb_.bind();
    manager.submit(film_resolve_ps_, view);
  }
  else {
    unf_resolve_tx_ = final_tx;
    unf_overscan_offset_ = int2(overscan_px_);
    output_fb_.ensure(GPU_ATTACHMENT_NONE, GPU_ATTACHMENT_TEXTURE(color));
    output_fb_.bind();
    manager.submit(film_resolve_ps_, view);

    if (render_passes.is_display_override()) {
      render_passes.display_viewport_pass(manager, view, output_fb_);
    }
  }

  if (is_viewport_compositor_enabled_) {
    render_passes.write_viewport_compositor_passes(manager);
  }

  if (depth != nullptr) {
    unf_depth_tx_ = crop_depth_src ? crop_depth_src : sample_depth_tx_.gpu_texture();
    output_depth_fb_.ensure(GPU_ATTACHMENT_TEXTURE(depth));
    output_depth_fb_.bind();
    manager.submit(film_crop_depth_ps_, view);
  }

  if (has_bloom_only) {
    bloom_only_tx_.release();
  }
  if (has_bloom_out) {
    bloom_out_tx_.release();
  }
  if (has_taa_accum) {
    taa_accum_tx_.release();
  }
  if (need_scene_color) {
    scene_color_ptr_ = nullptr;
  }
  if (gtao_active) {
    gtao_horizon_tx_.release();
  }
  gtao_horizon_ptr_ = nullptr;
  render_passes.release_sample_buffers();
  sample_color_tx_.release();
  sample_depth_tx_.release();
  prepass_depth_tx_.release();
  prepass_depth_ptr_ = nullptr;
}

void Instance::draw(Manager &manager)
{
  DefaultTextureList *dtxl = draw_ctx->viewport_texture_list_get();
  draw_to(manager, View::default_get(), dtxl->color, dtxl->depth);
}

void Instance::read_render_passes(RenderLayer *layer,
                                  const ViewLayer *view_layer,
                                  const char *viewname,
                                  const rcti &rect)
{
  render_passes.read_render_passes(layer, view_layer, viewname, rect);
}

void Instance::store_metadata(RenderResult *render_result)
{
  render_passes.store_metadata(render_result);
}

}  // namespace blender::goo
