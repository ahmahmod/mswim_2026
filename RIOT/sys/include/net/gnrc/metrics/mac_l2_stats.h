/* ========================= mac_l2_stats.h (NEW VERSION) ========================= */
#ifndef MAC_L2_STATS_H
#define MAC_L2_STATS_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief Start periodic printing of L2/MAC stats for all netifs.
 *
 * @param period_ms  Sampling period in milliseconds (e.g., 1000, 5000).
 */
void mac_l2_stats_init(uint32_t period_ms);

#ifdef __cplusplus
}
#endif

#endif /* MAC_L2_STATS_H */
