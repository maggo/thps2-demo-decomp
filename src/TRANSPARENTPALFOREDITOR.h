#ifndef TRANSPARENTPALFOREDITOR_INC_H
#define TRANSPARENTPALFOREDITOR_INC_H
#include "PSX.h"

/*
 * PAL defines this editor palette-mode word in its small data.  LEVELGEN retains its
 * target-proven absolute-address import view.
 */
#ifdef TRANSPARENTPALFOREDITOR_ABSOLUTE_DECLARATION
#define TRANSPARENTPALFOREDITOR_DECL_ATTR PSX_SECTION(".data")
#else
#define TRANSPARENTPALFOREDITOR_DECL_ATTR
#endif

/** Whether palette uploads should retain transparent colours for the editor. */
extern int TransparentPalForEditor TRANSPARENTPALFOREDITOR_DECL_ATTR;

#undef TRANSPARENTPALFOREDITOR_DECL_ATTR
#undef TRANSPARENTPALFOREDITOR_ABSOLUTE_DECLARATION

#endif // TRANSPARENTPALFOREDITOR_INC_H
