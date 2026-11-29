/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#include "infos/goo_post_infos.hh"

#if defined(GOO_EXPORT_COLOR)
COMPUTE_SHADER_CREATE_INFO(goo_pass_export_color)
#elif defined(GOO_EXPORT_VALUE)
COMPUTE_SHADER_CREATE_INFO(goo_pass_export_value)
#elif defined(GOO_EXPORT_2D)
COMPUTE_SHADER_CREATE_INFO(goo_pass_export_2d)
#endif

void main()
{
  int2 texel = int2(gl_GlobalInvocationID.xy);
  if (any(greaterThanEqual(texel, output_extent))) {
    return;
  }

#if defined(GOO_EXPORT_COLOR)
  float4 val = texelFetch(src_tx, int3(texel, max(src_layer, 0)), 0);
  imageStoreFast(dst_img, texel, val);
#elif defined(GOO_EXPORT_VALUE)
  float v = texelFetch(src_tx, int3(texel, max(src_layer, 0)), 0).r;
  imageStoreFast(dst_img, texel, float4(v));
#elif defined(GOO_EXPORT_2D)
  float4 val = texelFetch(src_2d_tx, texel, 0);
  imageStoreFast(dst_img, texel, val);
#endif
}
