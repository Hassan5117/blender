/* SPDX-FileCopyrightText: 2026 Goo Engine port contributors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#pragma once
/* This file is replaced at runtime by `goo_material.cc`. The content below is only a valid
 * placeholder so the file passes build-time linting. */
#pragma runtime_generated

#include "goo_geom_types_lib.glsl"
#include "goo_nodetree_lib.glsl"

#ifndef NODETREE_FUNCTIONS /* Needed for linting. */
#  define NODETREE_FUNCTIONS

void attrib_load(WorldPoint /*domain*/) {}

Closure nodetree_surface(float /*closure_rand*/)
{
  return Closure(0);
}

void fragment_displacement() {}

#endif
