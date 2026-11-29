/* SPDX-FileCopyrightText: 2023 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup spoutliner
 */

#include "DNA_armature_types.h"
#include "DNA_object_types.h"
#include "DNA_outliner_types.h"
#include "DNA_space_types.h"

#include "BLI_listbase.h"

#include "BLT_translation.hh"

#include "../outliner_intern.hh"

#include "tree_element_pose.hh"

namespace blender {

struct bConstraint;

namespace ed::outliner {

TreeElementPoseBase::TreeElementPoseBase(TreeElement &legacy_te, Object &object)
    : AbstractTreeElement(legacy_te), object_(object)
{
  BLI_assert(legacy_te.store_elem->type == TSE_POSE_BASE);
  legacy_te.name = IFACE_("Pose");
}

void TreeElementPoseBase::expand(SpaceOutliner &space_outliner) const
{
  bArmature *arm = id_cast<bArmature *>(object_.data);

  /* channels undefined in editmode, but we want the 'tenla' pose icon itself */
  if ((arm->edbo == nullptr) && (object_.mode & OB_MODE_POSE)) {
    const bool filter_flagged = (space_outliner.filter & SO_FILTER_NO_BONE_FLAG) != 0;
    int const_index = 1000; /* ensure unique id for bone constraints */

    for (const auto [a, pchan] : object_.pose->chanbase.enumerate()) {
      pchan.temp = nullptr;
      if (filter_flagged && (pchan.drawflag & PCHAN_DRAW_HIDE_OUTLINER)) {
        continue;
      }

      TreeElement *ten = add_element(
          &legacy_te_.subtree, &object_.id, &pchan, &legacy_te_, TSE_POSE_CHANNEL, a);
      pchan.temp = static_cast<void *>(ten);

      if (!pchan.constraints.is_empty()) {
        // Object *target;
        TreeElement *tenla1 = add_element(
            &ten->subtree, &object_.id, nullptr, ten, TSE_CONSTRAINT_BASE, 0);
        // char *str;

        for (bConstraint &con : pchan.constraints) {
          add_element(&tenla1->subtree, &object_.id, &con, tenla1, TSE_CONSTRAINT, const_index);
          /* possible add all other types links? */
        }
        const_index++;
      }
    }
    /* make hierarchy */
    TreeElement *ten = static_cast<TreeElement *>(legacy_te_.subtree.first);
    while (ten) {
      TreeElement *nten = ten->next;
      TreeStoreElem *tselem = TREESTORE(ten);
      if (tselem->type == TSE_POSE_CHANNEL) {
        bPoseChannel *pchan = static_cast<bPoseChannel *>(ten->directdata);
        bPoseChannel *parent_pchan = pchan->parent;
        while (parent_pchan != nullptr && parent_pchan->temp == nullptr) {
          parent_pchan = parent_pchan->parent;
        }
        if (parent_pchan != nullptr) {
          TreeElement *par = static_cast<TreeElement *>(parent_pchan->temp);
          BLI_remlink(&legacy_te_.subtree, ten);
          BLI_addtail(&par->subtree, ten);
          ten->parent = par;
        }
      }
      ten = nten;
    }
  }
}

/* -------------------------------------------------------------------- */

TreeElementPoseChannel::TreeElementPoseChannel(TreeElement &legacy_te,
                                               Object & /*object*/,
                                               bPoseChannel &pchan)
    : AbstractTreeElement(legacy_te), /* object_(object), */ pchan_(pchan)
{
  BLI_assert(legacy_te.store_elem->type == TSE_POSE_CHANNEL);
  legacy_te.name = pchan_.name;
  legacy_te.directdata = &pchan_;
}

}  // namespace ed::outliner
}  // namespace blender
