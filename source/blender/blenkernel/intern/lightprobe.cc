/* SPDX-FileCopyrightText: Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup bke
 */

#include <atomic>
#include <cstring>

#include "MEM_safe_multiply.h"

#include "DNA_collection_types.h"
#include "DNA_lightprobe_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"

#include "BLI_math_base.h"
#include "BLI_string.h"
#include "BLI_string_utf8.h"
#include "BLI_utildefines.h"
#include "BLI_vector.hh"

#include "BKE_idtype.hh"
#include "BKE_lib_id.hh"
#include "BKE_lib_query.hh"
#include "BKE_lightprobe.h"

#include "BLT_translation.hh"

#include "BLO_read_write.hh"

namespace blender {

static void lightprobe_init_data(ID *id)
{
  LightProbe *probe = id_cast<LightProbe *>(id);
  INIT_DEFAULT_STRUCT_AFTER(probe, id);
}

static void lightprobe_foreach_id(ID *id, LibraryForeachIDData *data)
{
  LightProbe *probe = id_cast<LightProbe *>(id);

  BKE_LIB_FOREACHID_PROCESS_IDSUPER(data, probe->visibility_grp, IDWALK_CB_NOP);
}

static void lightprobe_blend_write(BlendWriter *writer, ID *id, const void *id_address)
{
  LightProbe *prb = id_cast<LightProbe *>(id);

  /* write LibData */
  writer->write_id_struct(id_address, prb);
  BKE_id_blend_write(writer, &prb->id);
}

IDTypeInfo IDType_ID_LP = {
    .id_code = LightProbe::id_type,
    .id_filter = FILTER_ID_LP,
    .dependencies_id_types = FILTER_ID_IM,
    .main_listbase_index = INDEX_ID_LP,
    .struct_size = sizeof(LightProbe),
    .name = "LightProbe",
    .name_plural = N_("lightprobes"),
    .translation_context = BLT_I18NCONTEXT_ID_LIGHTPROBE,
    .flags = IDTYPE_FLAGS_APPEND_IS_REUSABLE,
    .asset_type_info = nullptr,

    .init_data = lightprobe_init_data,
    .copy_data = nullptr,
    .free_data = nullptr,
    .make_local = nullptr,
    .foreach_id = lightprobe_foreach_id,
    .foreach_cache = nullptr,
    .foreach_path = nullptr,
    .foreach_working_space_color = nullptr,
    .owner_pointer_get = nullptr,

    .blend_write = lightprobe_blend_write,
    .blend_read_data = nullptr,
    .blend_read_after_liblink = nullptr,

    .blend_read_undo_preserve = nullptr,

    .lib_override_apply_post = nullptr,
};

void BKE_lightprobe_type_set(LightProbe *probe, const eLightProbeType lightprobe_type)
{
  probe->type = lightprobe_type;

  switch (probe->type) {
    case LIGHTPROBE_TYPE_VOLUME:
      probe->distinf = 0.3f;
      probe->falloff = 1.0f;
      probe->clipsta = 0.01f;
      break;
    case LIGHTPROBE_TYPE_PLANE:
      probe->distinf = 0.1f;
      probe->falloff = 0.5f;
      probe->clipsta = 0.001f;
      break;
    case LIGHTPROBE_TYPE_SPHERE:
      probe->attenuation_type = LIGHTPROBE_SHAPE_ELIPSOID;
      break;
    default:
      BLI_assert_msg(0, "LightProbe type not configured.");
      break;
  }
}

LightProbe *BKE_lightprobe_add(Main *bmain, const char *name)
{
  LightProbe *probe;

  probe = BKE_id_new<LightProbe>(bmain, name);

  return probe;
}

static void lightprobe_grid_cache_frame_blend_write(BlendWriter *writer,
                                                    const LightProbeGridCacheFrame *cache)
{
  writer->write_struct_array(cache->block_len, cache->block_infos);

  int64_t sample_count = BKE_lightprobe_grid_cache_frame_sample_count(cache);

  writer->write_float3_array(sample_count, reinterpret_cast<float *>(cache->irradiance.L0));
  writer->write_float3_array(sample_count, reinterpret_cast<float *>(cache->irradiance.L1_a));
  writer->write_float3_array(sample_count, reinterpret_cast<float *>(cache->irradiance.L1_b));
  writer->write_float3_array(sample_count, reinterpret_cast<float *>(cache->irradiance.L1_c));

  writer->write_float_array(sample_count, cache->visibility.L0);
  writer->write_float_array(sample_count, cache->visibility.L1_a);
  writer->write_float_array(sample_count, cache->visibility.L1_b);
  writer->write_float_array(sample_count, cache->visibility.L1_c);

  writer->write_int8_array(sample_count, reinterpret_cast<int8_t *>(cache->connectivity.validity));
}

static void lightprobe_grid_cache_frame_blend_read(BlendDataReader *reader,
                                                   LightProbeGridCacheFrame *cache)
{
  if (!ELEM(
          cache->data_layout, LIGHTPROBE_CACHE_ADAPTIVE_RESOLUTION, LIGHTPROBE_CACHE_UNIFORM_GRID))
  {
    /* Do not try to read data from incompatible layout. Clear all pointers. */
    *cache = LightProbeGridCacheFrame{};
    return;
  }

  BLO_read_array_and_validate_size(reader, &cache->block_infos, &cache->block_len);

  int64_t sample_count = BKE_lightprobe_grid_cache_frame_sample_count(cache);

  /* Baking data is not stored. */
  cache->baking.L0 = nullptr;
  cache->baking.L1_a = nullptr;
  cache->baking.L1_b = nullptr;
  cache->baking.L1_c = nullptr;
  cache->baking.virtual_offset = nullptr;
  cache->baking.validity = nullptr;
  cache->surfels = nullptr;
  cache->surfels_len = 0;

  bool ok = true;
  ok &= BLO_read_array(reader, reinterpret_cast<float **>(&cache->irradiance.L0), sample_count, 3);
  ok &= BLO_read_array(
      reader, reinterpret_cast<float **>(&cache->irradiance.L1_a), sample_count, 3);
  ok &= BLO_read_array(
      reader, reinterpret_cast<float **>(&cache->irradiance.L1_b), sample_count, 3);
  ok &= BLO_read_array(
      reader, reinterpret_cast<float **>(&cache->irradiance.L1_c), sample_count, 3);

  ok &= BLO_read_array(reader, &cache->visibility.L0, sample_count);
  ok &= BLO_read_array(reader, &cache->visibility.L1_a, sample_count);
  ok &= BLO_read_array(reader, &cache->visibility.L1_b, sample_count);
  ok &= BLO_read_array(reader, &cache->visibility.L1_c, sample_count);

  ok &= BLO_read_array(reader, &cache->connectivity.validity, sample_count);

  if (!ok) {
    cache->block_len = 0;
  }
}

void BKE_lightprobe_cache_blend_write(BlendWriter *writer, LightProbeObjectCache *cache)
{
  if (cache->grid_static_cache != nullptr) {
    writer->write_struct(cache->grid_static_cache);
    lightprobe_grid_cache_frame_blend_write(writer, cache->grid_static_cache);
  }
}

void BKE_lightprobe_cache_blend_read(BlendDataReader *reader, LightProbeObjectCache *cache)
{
  if (cache->grid_static_cache != nullptr) {
    BLO_read_struct(reader, LightProbeGridCacheFrame, &cache->grid_static_cache);
    lightprobe_grid_cache_frame_blend_read(reader, cache->grid_static_cache);
  }
}

template<typename T> static void spherical_harmonic_free(T &data)
{
  MEM_SAFE_DELETE(data.L0);
  MEM_SAFE_DELETE(data.L1_a);
  MEM_SAFE_DELETE(data.L1_b);
  MEM_SAFE_DELETE(data.L1_c);
}

template<typename DataT, typename T> static void spherical_harmonic_copy(T &dst, T &src)
{
  dst.L0 = MEM_dupalloc(src.L0);
  dst.L1_a = MEM_dupalloc(src.L1_a);
  dst.L1_b = MEM_dupalloc(src.L1_b);
  dst.L1_c = MEM_dupalloc(src.L1_c);
}

LightProbeGridCacheFrame *BKE_lightprobe_grid_cache_frame_create()
{
  LightProbeGridCacheFrame *cache = MEM_new<LightProbeGridCacheFrame>("LightProbeGridCacheFrame");
  return cache;
}

LightProbeGridCacheFrame *BKE_lightprobe_grid_cache_frame_copy(LightProbeGridCacheFrame *src)
{
  LightProbeGridCacheFrame *dst = MEM_dupalloc(src);
  dst->block_infos = MEM_dupalloc(src->block_infos);
  spherical_harmonic_copy<float[3]>(dst->irradiance, src->irradiance);
  spherical_harmonic_copy<float>(dst->visibility, src->visibility);
  dst->connectivity.validity = MEM_dupalloc(src->connectivity.validity);
  /* NOTE: Don't copy baking since it wouldn't be freed nor updated after completion. */
  dst->baking.L0 = nullptr;
  dst->baking.L1_a = nullptr;
  dst->baking.L1_b = nullptr;
  dst->baking.L1_c = nullptr;
  dst->baking.virtual_offset = nullptr;
  dst->baking.validity = nullptr;
  dst->surfels = nullptr;
  return dst;
}

void BKE_lightprobe_grid_cache_frame_free(LightProbeGridCacheFrame *cache)
{
  MEM_SAFE_DELETE(cache->block_infos);
  spherical_harmonic_free(cache->baking);
  spherical_harmonic_free(cache->irradiance);
  spherical_harmonic_free(cache->visibility);
  MEM_SAFE_DELETE(cache->baking.validity);
  MEM_SAFE_DELETE(cache->connectivity.validity);
  MEM_SAFE_DELETE_VOID(cache->surfels);
  MEM_SAFE_DELETE(cache->baking.virtual_offset);

  MEM_SAFE_DELETE(cache);
}

void BKE_lightprobe_cache_create(Object *object)
{
  BLI_assert(object->lightprobe_cache == nullptr);

  object->lightprobe_cache = MEM_new<LightProbeObjectCache>("LightProbeObjectCache");
}

LightProbeObjectCache *BKE_lightprobe_cache_copy(LightProbeObjectCache *src_cache)
{
  BLI_assert(src_cache != nullptr);

  LightProbeObjectCache *dst_cache = MEM_dupalloc(src_cache);

  if (src_cache->grid_static_cache) {
    dst_cache->grid_static_cache = BKE_lightprobe_grid_cache_frame_copy(
        src_cache->grid_static_cache);
  }
  return dst_cache;
}

void BKE_lightprobe_cache_free(Object *object)
{
  if (object->lightprobe_cache == nullptr) {
    return;
  }

  LightProbeObjectCache *cache = object->lightprobe_cache;

  if (cache->shared == false) {
    if (cache->grid_static_cache != nullptr) {
      BKE_lightprobe_grid_cache_frame_free(cache->grid_static_cache);
    }
  }

  MEM_SAFE_DELETE(object->lightprobe_cache);
}

int64_t BKE_lightprobe_grid_cache_frame_sample_count(const LightProbeGridCacheFrame *cache)
{
  /* Overflow is checked to detect invalid file reads. */
  int64_t result;
  if (cache->data_layout == LIGHTPROBE_CACHE_ADAPTIVE_RESOLUTION) {
    const int block_size = cache->block_size;
    if (!MEM_size_safe_multiply(block_size, block_size, &result) ||
        !MEM_size_safe_multiply(result, block_size, &result) ||
        !MEM_size_safe_multiply(result, cache->block_len, &result))
    {
      return INT64_MAX;
    }
    return result;
  }
  /* LIGHTPROBE_CACHE_UNIFORM_GRID */
  if (!MEM_size_safe_multiply(cache->size[0], cache->size[1], &result) ||
      !MEM_size_safe_multiply(result, cache->size[2], &result))
  {
    return INT64_MAX;
  }
  return result;
}

static std::atomic<uint64_t> g_lightcache_revision{1};

static size_t lightcache_texture_element_size(eLightCacheTexture_DataType type)
{
  switch (type) {
    case LIGHTCACHETEX_BYTE:
      return 1;
    case LIGHTCACHETEX_HALF:
      return 2;
    case LIGHTCACHETEX_UINT:
    case LIGHTCACHETEX_FLOAT:
      return 4;
    default:
      return 0;
  }
}

static bool lightcache_texture_element_count(const LightCacheTexture &tex, int64_t &r_count)
{
  if (tex.tex_size[0] <= 0 || tex.tex_size[1] <= 0 || tex.tex_size[2] < 0 || tex.components <= 0 ||
      tex.components > 4)
  {
    return false;
  }
  int64_t count = 0;
  if (!MEM_size_safe_multiply(int64_t(tex.tex_size[0]), int64_t(tex.tex_size[1]), &count) ||
      !MEM_size_safe_multiply(count, int64_t(max_ii(tex.tex_size[2], 1)), &count) ||
      !MEM_size_safe_multiply(count, int64_t(tex.components), &count))
  {
    return false;
  }
  r_count = count;
  return true;
}

static size_t lightcache_texture_byte_size(const LightCacheTexture &tex)
{
  if (tex.data == nullptr) {
    return 0;
  }
  int64_t count = 0;
  const size_t elem_size = lightcache_texture_element_size(tex.data_type);
  size_t byte_size = 0;
  if (elem_size == 0 || !lightcache_texture_element_count(tex, count) ||
      !MEM_size_safe_multiply(size_t(count), elem_size, &byte_size))
  {
    return 0;
  }
  return byte_size;
}

static void lightcache_texture_free(LightCacheTexture &tex)
{
  tex.tex = nullptr;
  MEM_SAFE_DELETE(tex.data);
}

static void lightcache_texture_copy(LightCacheTexture &dst, const LightCacheTexture &src)
{
  dst = src;
  dst.tex = nullptr;
  dst.data = nullptr;
  if (src.data != nullptr) {
    const size_t byte_size = lightcache_texture_byte_size(src);
    if (byte_size > 0) {
      dst.data = MEM_new_array_uninitialized<char>(byte_size, __func__);
      std::memcpy(dst.data, src.data, byte_size);
    }
  }
}

static void lightcache_texture_blend_write(BlendWriter *writer, const LightCacheTexture &tex)
{
  int64_t count = 0;
  if (tex.data == nullptr || !lightcache_texture_element_count(tex, count)) {
    return;
  }
  switch (tex.data_type) {
    case LIGHTCACHETEX_BYTE:
      writer->write_uint8_array(count, reinterpret_cast<const uint8_t *>(tex.data));
      break;
    case LIGHTCACHETEX_HALF:
      writer->write_int16_array(count, reinterpret_cast<const int16_t *>(tex.data));
      break;
    case LIGHTCACHETEX_UINT:
      writer->write_uint32_array(count, reinterpret_cast<const uint32_t *>(tex.data));
      break;
    case LIGHTCACHETEX_FLOAT:
      writer->write_float_array(count, reinterpret_cast<const float *>(tex.data));
      break;
    default:
      break;
  }
}

static bool lightcache_texture_blend_read_data(BlendDataReader *reader, LightCacheTexture &tex)
{
  tex.tex = nullptr;
  if (tex.data == nullptr) {
    return true;
  }
  int64_t count = 0;
  if (!lightcache_texture_element_count(tex, count)) {
    tex.data = nullptr;
    return false;
  }
  bool ok = false;
  switch (tex.data_type) {
    case LIGHTCACHETEX_BYTE:
      ok = BLO_read_array(reader, reinterpret_cast<uint8_t **>(&tex.data), count);
      break;
    case LIGHTCACHETEX_HALF:
      ok = BLO_read_array(reader, reinterpret_cast<int16_t **>(&tex.data), count);
      break;
    case LIGHTCACHETEX_UINT:
      ok = BLO_read_array(reader, reinterpret_cast<uint32_t **>(&tex.data), count);
      break;
    case LIGHTCACHETEX_FLOAT:
      ok = BLO_read_array(reader, reinterpret_cast<float **>(&tex.data), count);
      break;
    default:
      tex.data = nullptr;
      return false;
  }
  if (!ok) {
    tex.data = nullptr;
  }
  return ok;
}

LightCache *BKE_lightcache_create(int cube_len, int grid_len, int mips_len)
{
  LightCache *lcache = MEM_new<LightCache>(__func__);
  lcache->version = LIGHTCACHE_GOO_OCT_SH_VERSION;
  lcache->type = LIGHTCACHE_TYPE_STATIC;
  lcache->cube_len = cube_len;
  lcache->grid_len = grid_len;
  lcache->mips_len = mips_len;
  if (mips_len > 0) {
    lcache->cube_mips = MEM_new_array_zeroed<LightCacheTexture>(size_t(mips_len), __func__);
  }
  g_lightcache_revision.fetch_add(1, std::memory_order_relaxed);
  return lcache;
}

LightCache *BKE_lightcache_copy(const LightCache *src_cache)
{
  if (src_cache == nullptr) {
    return nullptr;
  }
  LightCache *dst = MEM_new<LightCache>(__func__, *src_cache);
  dst->grid_tx.data = nullptr;
  dst->grid_tx.tex = nullptr;
  dst->cube_tx.data = nullptr;
  dst->cube_tx.tex = nullptr;
  dst->cube_mips = nullptr;
  dst->cube_data = nullptr;
  dst->grid_data = nullptr;

  lightcache_texture_copy(dst->grid_tx, src_cache->grid_tx);
  lightcache_texture_copy(dst->cube_tx, src_cache->cube_tx);

  if (src_cache->cube_mips != nullptr && src_cache->mips_len > 0) {
    dst->cube_mips = MEM_new_array_zeroed<LightCacheTexture>(size_t(src_cache->mips_len),
                                                             __func__);
    for (int i = 0; i < src_cache->mips_len; i++) {
      lightcache_texture_copy(dst->cube_mips[i], src_cache->cube_mips[i]);
    }
  }
  else {
    dst->mips_len = 0;
  }

  if (src_cache->cube_data != nullptr && src_cache->cube_len > 0) {
    dst->cube_data = MEM_new_array_uninitialized<LightProbeCache>(size_t(src_cache->cube_len),
                                                                  __func__);
    std::memcpy(
        dst->cube_data, src_cache->cube_data, size_t(src_cache->cube_len) * sizeof(LightProbeCache));
  }
  if (src_cache->grid_data != nullptr && src_cache->grid_len > 0) {
    dst->grid_data = MEM_new_array_uninitialized<LightGridCache>(size_t(src_cache->grid_len),
                                                                 __func__);
    std::memcpy(
        dst->grid_data, src_cache->grid_data, size_t(src_cache->grid_len) * sizeof(LightGridCache));
  }

  g_lightcache_revision.fetch_add(1, std::memory_order_relaxed);
  return dst;
}

void BKE_lightcache_free(LightCache *lcache)
{
  if (lcache == nullptr) {
    return;
  }
  lightcache_texture_free(lcache->grid_tx);
  lightcache_texture_free(lcache->cube_tx);
  if (lcache->cube_mips != nullptr) {
    for (int i = 0; i < lcache->mips_len; i++) {
      lightcache_texture_free(lcache->cube_mips[i]);
    }
    MEM_SAFE_DELETE(lcache->cube_mips);
  }
  MEM_SAFE_DELETE(lcache->cube_data);
  MEM_SAFE_DELETE(lcache->grid_data);
  MEM_delete(lcache);
  g_lightcache_revision.fetch_add(1, std::memory_order_relaxed);
}

size_t BKE_lightcache_data_size(const LightCache *lcache)
{
  if (lcache == nullptr) {
    return 0;
  }
  size_t total = sizeof(LightCache);
  total += lightcache_texture_byte_size(lcache->grid_tx);
  total += lightcache_texture_byte_size(lcache->cube_tx);
  if (lcache->cube_mips != nullptr && lcache->mips_len > 0) {
    total += size_t(lcache->mips_len) * sizeof(LightCacheTexture);
    for (int i = 0; i < lcache->mips_len; i++) {
      total += lightcache_texture_byte_size(lcache->cube_mips[i]);
    }
  }
  if (lcache->cube_data != nullptr && lcache->cube_len > 0) {
    total += size_t(lcache->cube_len) * sizeof(LightProbeCache);
  }
  if (lcache->grid_data != nullptr && lcache->grid_len > 0) {
    total += size_t(lcache->grid_len) * sizeof(LightGridCache);
  }
  return total;
}

uint64_t BKE_lightcache_revision_get()
{
  return g_lightcache_revision.load(std::memory_order_relaxed);
}

void BKE_scene_lightcache_info_update(SceneEEVEE *eevee)
{
  if (eevee == nullptr) {
    return;
  }
  const LightCache *lcache = eevee->light_cache_data;
  if (lcache == nullptr) {
    BLI_strncpy_utf8(
        eevee->light_cache_info, IFACE_("No light cache in memory"), sizeof(eevee->light_cache_info));
  }
  else if ((lcache->flag & LIGHTCACHE_BAKING) != 0) {
    BLI_strncpy_utf8(
        eevee->light_cache_info, IFACE_("Baking light cache..."), sizeof(eevee->light_cache_info));
  }
  else if (lcache->version != LIGHTCACHE_GOO_OCT_SH_VERSION ||
           (lcache->flag & LIGHTCACHE_NOT_USABLE) != 0)
  {
    BLI_strncpy_utf8(eevee->light_cache_info,
                     IFACE_("Incompatible light cache version, please bake again"),
                     sizeof(eevee->light_cache_info));
  }
  else {
    char size_str[BLI_STR_FORMAT_INT64_BYTE_UNIT_SIZE];
    const size_t size = BKE_lightcache_data_size(lcache);
    BLI_str_format_byte_unit(size_str, static_cast<long long int>(size), true);
    BLI_snprintf_utf8(
        eevee->light_cache_info, sizeof(eevee->light_cache_info), IFACE_("%s in memory"), size_str);
  }
}

void BKE_lightcache_blend_write(BlendWriter *writer, const LightCache *lcache)
{
  if (lcache == nullptr) {
    return;
  }
  LightCache copy = *lcache;
  copy.flag &= ~LIGHTCACHE_BAKING;
  copy.grid_tx.tex = nullptr;
  copy.cube_tx.tex = nullptr;
  writer->write_struct_at_address(lcache, &copy);

  lightcache_texture_blend_write(writer, lcache->grid_tx);
  lightcache_texture_blend_write(writer, lcache->cube_tx);

  if (lcache->cube_mips != nullptr && lcache->mips_len > 0) {
    Vector<LightCacheTexture> mips_copy;
    mips_copy.reserve(lcache->mips_len);
    for (int i = 0; i < lcache->mips_len; i++) {
      LightCacheTexture mip = lcache->cube_mips[i];
      mip.tex = nullptr;
      mips_copy.append(mip);
    }
    writer->write_struct_array_at_address(lcache->mips_len, lcache->cube_mips, mips_copy.data());
    for (int i = 0; i < lcache->mips_len; i++) {
      lightcache_texture_blend_write(writer, lcache->cube_mips[i]);
    }
  }
  if (lcache->cube_data != nullptr && lcache->cube_len > 0) {
    writer->write_struct_array(lcache->cube_len, lcache->cube_data);
  }
  if (lcache->grid_data != nullptr && lcache->grid_len > 0) {
    writer->write_struct_array(lcache->grid_len, lcache->grid_data);
  }
}

void BKE_lightcache_blend_read_data(BlendDataReader *reader, LightCache *lcache)
{
  if (lcache == nullptr) {
    return;
  }
  lcache->flag &= ~LIGHTCACHE_BAKING;

  bool ok = true;
  ok &= lightcache_texture_blend_read_data(reader, lcache->grid_tx);
  ok &= lightcache_texture_blend_read_data(reader, lcache->cube_tx);

  if (lcache->cube_mips != nullptr && lcache->mips_len > 0 && lcache->mips_len <= 16) {
    if (BLO_read_array(reader, &lcache->cube_mips, lcache->mips_len) &&
        lcache->cube_mips != nullptr)
    {
      for (int i = 0; i < lcache->mips_len; i++) {
        ok &= lightcache_texture_blend_read_data(reader, lcache->cube_mips[i]);
      }
    }
    else {
      lcache->cube_mips = nullptr;
      lcache->mips_len = 0;
      ok = false;
    }
  }
  else {
    lcache->cube_mips = nullptr;
    if (lcache->mips_len < 0 || lcache->mips_len > 16) {
      lcache->mips_len = 0;
      ok = false;
    }
  }

  if (lcache->cube_data != nullptr && lcache->cube_len > 0 && lcache->cube_len <= 1024) {
    if (!BLO_read_array(reader, &lcache->cube_data, lcache->cube_len)) {
      lcache->cube_data = nullptr;
      ok = false;
    }
  }
  else {
    lcache->cube_data = nullptr;
  }

  if (lcache->grid_data != nullptr && lcache->grid_len > 0 && lcache->grid_len <= 1024) {
    if (!BLO_read_array(reader, &lcache->grid_data, lcache->grid_len)) {
      lcache->grid_data = nullptr;
      ok = false;
    }
  }
  else {
    lcache->grid_data = nullptr;
  }

  if (!ok || lcache->version != LIGHTCACHE_GOO_OCT_SH_VERSION) {
    lcache->flag |= LIGHTCACHE_NOT_USABLE;
  }

  g_lightcache_revision.fetch_add(1, std::memory_order_relaxed);
}

}  // namespace blender
