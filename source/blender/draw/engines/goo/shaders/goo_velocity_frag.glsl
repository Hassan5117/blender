/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#include "infos/goo_effects_infos.hh"

FRAGMENT_SHADER_CREATE_INFO(goo_velocity_mesh)

void main()
{
  if (vel_interp.curr_clip.w <= 1e-6f) {
    out_velocity = float4(0.0f);
    return;
  }
  float2 curr_uv = (vel_interp.curr_clip.xy / vel_interp.curr_clip.w) * 0.5f + 0.5f;
  float2 prev_vel = (vel_interp.prev_clip.w > 1e-6f) ?
                        ((vel_interp.prev_clip.xy / vel_interp.prev_clip.w) * 0.5f + 0.5f - curr_uv) :
                        float2(0.0f);
  float2 next_vel = (vel_interp.next_clip.w > 1e-6f) ?
                        ((vel_interp.next_clip.xy / vel_interp.next_clip.w) * 0.5f + 0.5f - curr_uv) :
                        float2(0.0f);
  out_velocity = float4(prev_vel, next_vel);
}
