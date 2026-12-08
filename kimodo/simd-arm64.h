/* SPDX-License-Identifier: Apache-2.0 */
#pragma once

#ifndef __SSE2__

#include "sse2neon.h"

#ifndef _mm_permutevar_ps
#define _mm_permutevar_ps(a, b) kimodo_permutevar_ps((a), (b))
static inline __m128 kimodo_permutevar_ps(__m128 a, __m128i b) {
    uint32_t control[4];
    float values[4];
    _mm_storeu_si128((__m128i *)control, b);
    _mm_storeu_ps(values, a);
    return _mm_set_ps(values[control[3] & 3], values[control[2] & 3],
                      values[control[1] & 3], values[control[0] & 3]);
}
#endif

#endif
