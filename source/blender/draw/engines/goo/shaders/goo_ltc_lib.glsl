/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#pragma once

#include "eevee_defines.hh"
#include "eevee_ltc_lib.bsl.hh"
#include "eevee_ltc_lut_lib.bsl.hh"
#include "eevee_utility_tx.bsl.hh"
#include "goo_defines.hh"
#include "goo_shader_shared.hh"
#include "gpu_shader_math_base_lib.glsl"
#include "gpu_shader_math_constants_lib.glsl"
#include "gpu_shader_math_safe_lib.glsl"
#include "gpu_shader_math_vector_safe_lib.glsl"
#include "gpu_shader_utildefines_lib.glsl"

void goo_ltc_orthonormal_basis(float3 N, float3 &T, float3 &B)
{
  float3 up = (abs(N.z) < 0.999f) ? float3(0.0f, 0.0f, 1.0f) : float3(1.0f, 0.0f, 0.0f);
  T = safe_normalize(cross(up, N));
  B = cross(N, T);
}

/* Frostbite distance attenuation window when LA_CUSTOM_ATTENUATION is active. */
float goo_distance_attenuation(float dist_sqr, float inv_sqr_influence)
{
  if (inv_sqr_influence <= 0.0f) {
    return 1.0f;
  }
  float factor = dist_sqr * inv_sqr_influence;
  float fac = saturate(1.0f - factor * factor);
  return fac * fac;
}

float goo_ltc_common_attenuation(GooLightData ld, float3 P, float3 &to_light, float &dist_sqr, float &dist)
{
  to_light = ld.position_type.xyz - P;
  dist_sqr = dot(to_light, to_light);
  dist = sqrt(max(dist_sqr, 1e-8f));
  float3 L = to_light / dist;
  int light_type = int(ld.position_type.w + 0.5f);

  float att = goo_distance_attenuation(dist_sqr, ld.contact_shadow.w);
  if (light_type == GOO_LIGHT_SPOT) {
    float cos_angle = dot(-L, ld.direction_spot_cos.xyz);
    float spot_att = clamp((cos_angle - ld.direction_spot_cos.w) * ld.spot_shadow.x, 0.0f, 1.0f);
    att *= spot_att * spot_att;
  }
  else if (light_type == GOO_LIGHT_AREA) {
    /* Area emitters only shine in their forward hemisphere (-Z). */
    if (dot(-L, ld.direction_spot_cos.xyz) <= 1e-5f) {
      return 0.0f;
    }
  }
  return att;
}

float goo_ltc_disk_points_eval([[resource_table]] const UtilityTexture &util_tx,
                               float3 center_vec,
                               float3 Px,
                               float3 Py,
                               float sx,
                               float sy,
                               float3 N,
                               float3 V,
                               float3x3 Minv)
{
  float3 points[4];
  points[0] = center_vec + Px * (-sx) + Py * (-sy);
  points[1] = center_vec + Px * sx + Py * (-sy);
  points[2] = center_vec + Px * sx + Py * sy;
  points[3] = center_vec + Px * (-sx) + Py * sy;
  return eevee::ltc::evaluate_disk(util_tx.utility_tx, N, V, Minv, points);
}

float goo_ltc_rect_points_eval([[resource_table]] const UtilityTexture &util_tx,
                               float3 center_vec,
                               float3 Px,
                               float3 Py,
                               float sx,
                               float sy,
                               float3 N,
                               float3 V,
                               float3x3 Minv)
{
  float3 corners[4];
  corners[0] = center_vec + Px * sx + Py * (-sy);
  corners[1] = center_vec + Px * sx + Py * sy;
  corners[2] = center_vec + Px * (-sx) + Py * sy;
  corners[3] = center_vec + Px * (-sx) + Py * (-sy);
  return eevee::ltc::evaluate_quad(util_tx.utility_tx, corners, N, V, Minv);
}

float goo_ltc_diffuse(GooLightData ld, float3 P, float3 N, float3 V)
{
  [[resource_table]] const UtilityTexture util_tx = resource_table_get(UtilityTexture);
  int light_type = int(ld.position_type.w + 0.5f);

  if (light_type == GOO_LIGHT_SUN) {
    float3 L = safe_normalize(ld.position_type.xyz);
    float sin_r = max(ld.color_energy.a, 0.004f);
    float form_factor = saturate(sin_r * sin_r);
    if (form_factor > 1e-4f) {
      return eevee::ltc::detail::diffuse_sphere_integral(util_tx.utility_tx, dot(N, L), form_factor) *
             (1.0f / M_PI);
    }
    return max(0.0f, dot(N, L)) * (1.0f / M_PI);
  }

  float3 to_light;
  float dist_sqr;
  float dist;
  float att = goo_ltc_common_attenuation(ld, P, to_light, dist_sqr, dist);
  if (att <= 1e-6f) {
    return 0.0f;
  }

  if (light_type == GOO_LIGHT_AREA) {
    float sx = max(ld.right_sizex.w, 0.005f);
    float sy = max(ld.up_sizey.w, 0.005f);
    bool is_ellipse = (int(ld.shape_cascade.x + 0.5f) & GOO_LIGHT_FLAG_AREA_ELLIPSE) != 0;
    float inv_area = 1.0f / ((is_ellipse ? M_PI : 4.0f) * sx * sy);
    float3x3 ident = eevee::lut::ltc::unpack(eevee::lut::ltc::identity());
    float ltc = is_ellipse ?
                    goo_ltc_disk_points_eval(
                        util_tx, to_light, ld.right_sizex.xyz, ld.up_sizey.xyz, sx, sy, N, V, ident) :
                    goo_ltc_rect_points_eval(
                        util_tx, to_light, ld.right_sizex.xyz, ld.up_sizey.xyz, sx, sy, N, V, ident);
    return max(0.0f, att * inv_area * ltc);
  }

  float r = max(0.05f, ld.color_energy.a);
  float r_sqr = r * r;
  if (dist <= r) {
    return att / (M_PI * r_sqr);
  }
  float3 L = to_light / dist;
  float sin_sq = saturate(r_sqr / dist_sqr);
  return max(0.0f,
             att * eevee::ltc::detail::diffuse_sphere_integral(util_tx.utility_tx, dot(N, L), sin_sq) /
                 (M_PI * dist_sqr));
}

float goo_ltc_specular(GooLightData ld, float3 P, float3 N, float3 V, float roughness)
{
  [[resource_table]] const UtilityTexture util_tx = resource_table_get(UtilityTexture);
  int light_type = int(ld.position_type.w + 0.5f);

  float r_clamped = clamp(roughness, 0.01f, 1.0f);
  float NdotV = saturate(dot(N, V));
  float3x3 Minv = eevee::lut::ltc::unpack(
      eevee::lut::ltc::sample_utility_tx(util_tx, NdotV, r_clamped));

  if (light_type == GOO_LIGHT_SUN) {
    float3 L = safe_normalize(ld.position_type.xyz);
    float sin_r = max(ld.color_energy.a, 0.004f);
    float tan_r = sin_r * inversesqrt(max(1e-6f, 1.0f - sin_r * sin_r));
    /* Clamp disk radius below float32 cubic threshold for sharp highlights without precision loss. */
    float disk_r = max(tan_r, 0.01f);
    float norm = 1.0f / (M_PI * disk_r * disk_r / (1.0f + disk_r * disk_r));
    float3 Px, Py;
    goo_ltc_orthonormal_basis(L, Px, Py);
    float ltc = goo_ltc_disk_points_eval(util_tx, L, Px, Py, disk_r, disk_r, N, V, Minv);
    return max(0.0f, norm * ltc);
  }

  float3 to_light;
  float dist_sqr;
  float dist;
  float att = goo_ltc_common_attenuation(ld, P, to_light, dist_sqr, dist);
  if (att <= 1e-6f) {
    return 0.0f;
  }

  if (light_type == GOO_LIGHT_AREA) {
    float sx = max(ld.right_sizex.w, 0.005f);
    float sy = max(ld.up_sizey.w, 0.005f);
    bool is_ellipse = (int(ld.shape_cascade.x + 0.5f) & GOO_LIGHT_FLAG_AREA_ELLIPSE) != 0;
    float inv_area = 1.0f / ((is_ellipse ? M_PI : 4.0f) * sx * sy);
    float ltc = is_ellipse ?
                    goo_ltc_disk_points_eval(
                        util_tx, to_light, ld.right_sizex.xyz, ld.up_sizey.xyz, sx, sy, N, V, Minv) :
                    goo_ltc_rect_points_eval(
                        util_tx, to_light, ld.right_sizex.xyz, ld.up_sizey.xyz, sx, sy, N, V, Minv);
    return max(0.0f, att * inv_area * ltc);
  }

  float r = max(0.05f, ld.color_energy.a);
  float r_sqr = r * r;
  float inv_area = 1.0f / (M_PI * r_sqr);
  if (dist <= r * 1.001f) {
    return att * inv_area;
  }

  float3 L = to_light / dist;
  float disk_r = r * inversesqrt(max(1e-6f, 1.0f - r_sqr / dist_sqr));
  float3 Px, Py;
  goo_ltc_orthonormal_basis(L, Px, Py);
  float ltc = goo_ltc_disk_points_eval(util_tx, to_light, Px, Py, disk_r, disk_r, N, V, Minv);
  return max(0.0f, att * inv_area * ltc);
}
