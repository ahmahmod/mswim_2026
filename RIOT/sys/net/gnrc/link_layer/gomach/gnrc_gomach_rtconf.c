#include <string.h>
#include <errno.h>

#include "mutex.h"
#include "periph/rtt.h"

/* includes the compile-time defaults */
#include "net/gnrc/gomach/gomach.h"   /* adjust path to your gomach.h */
#include "net/gnrc/gomach/gnrc_gomach_rtconf.h"

#ifndef US_PER_MS
#define US_PER_MS (1000U)
#endif

/* IMPORTANT:
 * If the original code uses CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM to size arrays,
 * you must keep a compile-time max. Use the macro value as the compiled max.
 */
#define GOMACH_MAX_ALLOC_SENDER_NUM_COMPILED (CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM)

static mutex_t _lock = MUTEX_INIT;
static gnrc_gomach_rtconf_t _cfg;
static gnrc_gomach_rtconf_t _pending_cfg;
static uint8_t _pending_valid = 0;

static uint32_t _rtt_tick_us(void)
{
#ifdef RTT_FREQUENCY
    return (uint32_t)((1000LU * US_PER_MS) / RTT_FREQUENCY);
#else
    return 1000U;
#endif
}

static void _load_defaults(gnrc_gomach_rtconf_t *c)
{
    c->cp_duration_us     = CONFIG_GNRC_GOMACH_CP_DURATION_US;
    c->superframe_us      = CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US;
    c->cp_duration_max_us = GNRC_GOMACH_CP_DURATION_MAX_US;
    c->max_alloc_sender_num = CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM;
    c->use_tdma = CONFIG_GNRC_GOMACH_USE_TDMA; /* reserved for future use, set to 0 */
    // c->max_alloc_sender_num = 0;
    // c->use_tdma = 0; /* reserved for future use, set to 0 */
    // c->max_alloc_sender_num = 1;
    // c->use_tdma = 1; /* reserved for future use, set to 0 */
}

/* rules aligned with your existing header comments */
static int _validate_and_fix(gnrc_gomach_rtconf_t *c)
{
    if (!c) {
        return -EINVAL;
    }

    if (c->cp_duration_us == 0 || c->superframe_us == 0 || c->cp_duration_max_us == 0) {
        return -EINVAL;
    }

    /* Superframe must be >= RTT tick and >= 10 * CP_DURATION (same logic as header) */
    uint32_t min_sf = 10U * c->cp_duration_us;
    uint32_t tick = _rtt_tick_us();
    if (min_sf < tick) {
        min_sf = tick;
    }
    if (c->superframe_us < min_sf) {
        return -ERANGE;
    }

    /* CP max must be >= CP */
    if (c->cp_duration_max_us < c->cp_duration_us) {
        return -ERANGE;
    }

    /* Clamp runtime max_alloc_sender_num to compiled maximum to avoid OOB */
    if (c->max_alloc_sender_num == 0 && c->use_tdma) {
        return -EINVAL;
    }
    if (c->max_alloc_sender_num > GOMACH_MAX_ALLOC_SENDER_NUM_COMPILED) {
        c->max_alloc_sender_num = GOMACH_MAX_ALLOC_SENDER_NUM_COMPILED;
    }

    /* NEW: normalize the flag */
    c->use_tdma = (c->use_tdma != 0);

    return 0;
}

const gnrc_gomach_rtconf_t *gnrc_gomach_rtconf_get(void)
{
    return &_cfg;
}

int gnrc_gomach_rtconf_set(const gnrc_gomach_rtconf_t *c)
{
    if (!c) {
        return -EINVAL;
    }

    gnrc_gomach_rtconf_t tmp;
    memcpy(&tmp, c, sizeof(tmp));

    int rc = _validate_and_fix(&tmp);
    if (rc < 0) {
        printf("Invalid GoMacH config: %d", rc);
        return rc;
    }

    mutex_lock(&_lock);
    _pending_cfg = tmp;
    _pending_valid = 1;
    mutex_unlock(&_lock);

    return 0;
}

int gnrc_gomach_rtconf_set4(uint32_t cp_duration_us,
                            uint32_t superframe_us,
                            uint32_t cp_duration_max_us,
                            uint8_t  max_alloc_sender_num,
                            uint8_t  use_tdma)
{
    // (void)max_alloc_sender_num; /* currently unused, but validate_and_fix will check it */
    gnrc_gomach_rtconf_t tmp = {
        .cp_duration_us = cp_duration_us,
        .superframe_us = superframe_us,
        .cp_duration_max_us = cp_duration_max_us,
        .max_alloc_sender_num = max_alloc_sender_num,
        .use_tdma = use_tdma
    };

    int rc = _validate_and_fix(&tmp);
    if (rc < 0) {
        printf("Invalid GoMacH config: %d", rc);
        return rc;
    }

    mutex_lock(&_lock);
    _pending_cfg = tmp;
    _pending_valid = 1;
    mutex_unlock(&_lock);

    printf("GoMacH runtime config staged: CP %lu us, SF %lu us, CP max %lu us, Max alloc %u, TDMA %u\n",
           tmp.cp_duration_us, tmp.superframe_us, tmp.cp_duration_max_us,
           tmp.max_alloc_sender_num, tmp.use_tdma);

    return 0;
}

int gnrc_gomach_rtconf_has_pending(void)
{
    int ret;

    mutex_lock(&_lock);
    ret = _pending_valid;
    mutex_unlock(&_lock);

    return ret;
}

int gnrc_gomach_rtconf_commit_pending(gnrc_gomach_rtconf_t *old_cfg,
                                      gnrc_gomach_rtconf_t *new_cfg)
{
    int changed = 0;

    mutex_lock(&_lock);
    if (_pending_valid) {
        if (old_cfg) {
            *old_cfg = _cfg;
        }
        _cfg = _pending_cfg;
        if (new_cfg) {
            *new_cfg = _cfg;
        }
        _pending_valid = 0;
        changed = 1;
    }
    mutex_unlock(&_lock);

    return changed;
}

void gnrc_gomach_rtconf_reset_defaults(void)
{
    mutex_lock(&_lock);
    _load_defaults(&_cfg);
    _pending_cfg = _cfg;
    _pending_valid = 0;
    mutex_unlock(&_lock);
}

/* Call reset_defaults() explicitly from init if you prefer.
 * This constructor is optional; remove it if you want explicit init only.
 */
__attribute__((constructor))
static void _init_defaults_ctor(void)
{
    _load_defaults(&_cfg);
    _pending_cfg = _cfg;
    _pending_valid = 0;
}
