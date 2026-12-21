#ifndef CAMERALIST_INC_H
#define CAMERALIST_INC_H
#include "PSX.h"

struct CBody;

/**
 * Head of the active camera list, physically owned by CAMERA.cpp.
 *
 * CAMERA defines it in its small data and reaches it through $gp; consumers
 * form the absolute address recorded in their target objects.
 */
#ifdef CAMERALIST_OWNER_DECLARATIONS
#define CAMERALIST_DECL_ATTR
#else
#define CAMERALIST_DECL_ATTR PSX_SECTION(".data")
#endif

extern CBody *CameraList CAMERALIST_DECL_ATTR;

#undef CAMERALIST_DECL_ATTR

#endif // CAMERALIST_INC_H
