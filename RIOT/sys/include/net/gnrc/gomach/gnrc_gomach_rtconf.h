#ifndef GNRC_GOMACH_RTCONF_H
#define GNRC_GOMACH_RTCONF_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint32_t cp_duration_us;        /* CONFIG_GNRC_GOMACH_CP_DURATION_US */
    uint32_t superframe_us;         /* CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US */
    uint32_t cp_duration_max_us;    /* GNRC_GOMACH_CP_DURATION_MAX_US */
    uint8_t  max_alloc_sender_num;  /* CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM */
    uint8_t  use_tdma;              /* reserved for future use, set to 0 */
} gnrc_gomach_rtconf_t;

/* global runtime config access */
const gnrc_gomach_rtconf_t *gnrc_gomach_rtconf_get(void);

/* validated update (returns 0 on success, <0 on error) */
int gnrc_gomach_rtconf_set(const gnrc_gomach_rtconf_t *c);

/* convenience setter with 4 params */
int gnrc_gomach_rtconf_set4(uint32_t cp_duration_us,
                            uint32_t superframe_us,
                            uint32_t cp_duration_max_us,
                            uint8_t  max_alloc_sender_num,
                            uint8_t  use_tdma);

/* reset runtime config to compile-time defaults (macros) */
void gnrc_gomach_rtconf_reset_defaults(void);

int gnrc_gomach_rtconf_has_pending(void);

int gnrc_gomach_rtconf_commit_pending(gnrc_gomach_rtconf_t *old_cfg,
                                      gnrc_gomach_rtconf_t *new_cfg);

#ifdef __cplusplus
}
#endif

#endif
