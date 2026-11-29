/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup draw_engine
 *
 * Host/device shared structures for Goo lighting and shadow maps.
 */

#pragma once

#include "GPU_shader_shared_utils.hh"

#include "goo_defines.hh"

#ifndef GPU_SHADER
namespace blender::goo {
#endif

struct [[host_shared]] GooLightData {
  /** xyz: world position (point/spot/area) or normalized dir towards sun; w: float(type). */
  float4 position_type;
  /** rgb: irradiance (sun) or radiant intensity (point/spot/area); a: radius (sin(sun_angle*0.5) for sun). */
  float4 color_energy;
  /** xyz: normalized forward direction (-z_axis); w: cos(spotsize * 0.5). */
  float4 direction_spot_cos;
  /** x: spotblend_scale; y: shadow_slice_start (-1 if none); z: shadow_slice_count; w: diff_fac. */
  float4 spot_shadow;
  /** x: spec_fac; y: shadow_far; z: shadow_near; w: volume_fac. */
  float4 extra;
  /** Light group bitmask (128 bits, bit 0 of `.w` is default group 0). */
  int4 light_group_bits;
  /** x: contact_dist (<=0 disabled); y: contact_bias; z: contact_thickness; w: inv_sqr_influence. */
  float4 contact_shadow;
  /** xyz: normalized world +X axis; w: area half-width sx. */
  float4 right_sizex;
  /** xyz: normalized world +Y axis; w: area half-height sy. */
  float4 up_sizey;
  /** x: float(light_flags); y: cascade_fade; z: cascade_max_dist; w: cascade_exponent. */
  float4 shape_cascade;
};

struct [[host_shared]] GooLightBlock {
  struct GooLightData lights[GOO_MAX_LIGHTS];
  float4 world_ambient;
  /** x: gtao_distance; y: gtao_factor; z: gtao_quality; w: float(gtao_flags). */
  float4 gtao_params;
  /** x: float(sample_index); y: temporal_rand_u; z: temporal_rand_v; w: background_alpha (0 if film_transparent). */
  float4 sample_params;
  /** x: scene time (seconds); y: frame; z: soft_shadows (>0.5 enabled); w: unused. */
  float4 scene_time;
  int light_count;
  int shadow_slice_count;
  int _pad0;
  int _pad1;
};

struct [[host_shared]] GooShadowSlice {
  float4x4 vp;
  /** x: normal_bias; y: depth_bias; z: unused; w: texel_size. */
  float4 params;
};

struct [[host_shared]] GooShadowBlock {
  struct GooShadowSlice slices[GOO_MAX_SHADOW_SLICES];
};

struct [[host_shared]] GooPassBlock {
  int normal_id;
  int position_id;
  int diff_dir_id;
  int diff_col_id;

  int gloss_dir_id;
  int gloss_col_id;
  int emit_id;
  int env_id;

  int shadow_id;
  int ao_id;
  int aov_color_id;
  int aov_color_len;

  int depth_id;
  int mist_id;
  int aov_value_id;
  int aov_value_len;

  int color_layer_count;
  int value_layer_count;
  int crypto_flags;
  int crypto_levels;

  /** x: mist_scale, y: mist_bias, z: mist_exponent, w: env_fallback_enabled (>0.5 if no world shader). */
  float4 mist_params;
  float4 env_fallback;
  uint4 aov_hash[GOO_AOV_MAX / 4];
};

struct [[host_shared]] GooSHL2 {
  float4 sh[9];
};

struct [[host_shared]] GooSphereProbeData {
  float4x4 world_to_influence;
  float4x4 world_to_parallax;
  /** xyz: world location; w: falloff (0.001..1.0). */
  float4 location_falloff;
  /** x: layer; y: influence_shape; z: parallax_shape; w: custom_parallax (!= 0). */
  int4 params;
  /** x: intensity; y: parallax_distance; z: distinf; w: volume_rank. */
  float4 extra;
};

struct [[host_shared]] GooPlanarProbeData {
  float4x4 world_to_plane;
  float4x4 ref_vp;
  /** xyz: plane world normal; w: falloff. */
  float4 normal_falloff;
  /** x: float(layer_id); y: parallax_distance; z: intensity; w: unused. */
  float4 params;
};

struct [[host_shared]] GooVolumeProbeData {
  float4x4 world_to_volume;
  /** xyz: resolution (nx, ny, nz); w: cell offset into `goo_volume_sh_buf` (>= 1). */
  int4 res_offset;
  /** x: falloff; y: intensity; z: normal_bias; w: view_bias. */
  float4 params;
};

struct [[host_shared]] GooProbeBlock {
  float4 capture_clip_plane;
  /** x: ssr_quality; y: ssr_max_roughness; z: ssr_thickness; w: ssr_border_fade. */
  float4 ssr_params;
  /** x: ssr_firefly_fac; y: indirect_light_intensity; z: clamp_surface_indirect; w: float(GOO_ENV_MIPS). */
  float4 indirect_params;
  /** x: bg_opacity; y: bg_blur_lod; z: is_lookdev_bg; w: has_world_ibl. */
  float4 lookdev_params;
  /** x: sss_samples; y: sss_jitter_threshold; z: sss_active (>0.5); w: unused. */
  float4 sss_params;
  int sphere_probe_count;
  int planar_probe_count;
  int volume_probe_count;
  int capture_flags;
  int ssr_flags;
  int env_oct_res;
  int _pad0;
  int _pad1;
};

struct [[host_shared]] GooVolumeBlock {
  float4x4 obj_to_world;
  float4x4 world_to_obj;
  /** xyz: orco_mul; w: object bounds min Z in view space (or 0). */
  float4 orco_mul;
  /** xyz: orco_add; w: object bounds max Z in view space (or 0). */
  float4 orco_add;
  /** xyz: froxel tex size (W, H, D); w: volume flags (`GOO_VOL_FLAG_*`). */
  int4 froxel_size;
  /** xyz: 1.0 / froxel_size; w: shadow_steps. */
  float4 inv_froxel_size;
  /** x: depth_near; y: depth_far; z: depth_distribution; w: is_perspective (>0.5). */
  float4 depth_params;
  /** xy: coord_scale; zw: 1.0 / main_extent. */
  float4 coord_params;
  /** x: volumetric_light_clamp; y: clamp_volume_direct; z: clamp_volume_indirect; w: anisotropy_unused. */
  float4 clamp_params;
  /** x: scene time (seconds); y: frame; z, w: unused. */
  float4 scene_time;
};

struct [[host_shared]] GooDofBlock {
  /** x: coc_mul; y: coc_bias; z: fx_max_coc; w: is_persp (>0.5). */
  float4 coc_params;
  /** x: bokeh_blades; y: bokeh_rotation; z: bokeh_threshold; w: bokeh_neighbor_max. */
  float4 bokeh_params;
  /** xy: aniso_scale; zw: aniso_scale_inv. */
  float4 aniso_params;
  /** x: width; y: height; z: bokeh_denoise_fac * 1000; w: hq_slight_defocus (0/1). */
  float4 filter_params;
};

struct [[host_shared]] GooMBlurBlock {
  float4x4 prev_persmat;
  float4x4 curr_persmat;
  float4x4 next_persmat;
  /** x: max_blur_px; y: depth_scale; z: jitter_seed; w: motion_blur_shutter (unused=1.0). */
  float4 mblur_params;
  /** x: width; y: height; z: tile_x; w: tile_y. */
  int4 extent_params;
  /** x: vel_count; y, z, w: unused. */
  int4 vel_params;
};

struct [[host_shared]] GooVelocityObject {
  float4x4 prev_obmat;
  float4x4 next_obmat;
};

#ifndef GPU_SHADER
}  // namespace blender::goo
#endif
