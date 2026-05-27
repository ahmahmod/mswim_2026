#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "net/ipv6/addr.h"
#include "kernel_defines.h"

#define RPL_METRICS_MSG_TYPE   (0x7777)

typedef struct {
    /* Periodic printing */
    uint32_t period_ms;
    bool enabled;

    /* Control traffic counters */
    uint32_t tx_dio, tx_dis, tx_dao, tx_dao_ack;
    uint32_t rx_dio, rx_dis, rx_dao, rx_dao_ack;
    uint32_t tx_bytes, rx_bytes;

    /* Errors */
    uint32_t invalid_dio, invalid_dis, invalid_dao, invalid_dao_ack;
    uint32_t opt_parse_fail;

    /* Events */
    uint32_t joins;
    uint32_t parent_switches;
    uint32_t trickle_resets;
    uint32_t local_repairs;
    uint32_t version_updates;

    /* DAO-ACK latency */
    uint8_t  last_dao_seq;
    uint32_t last_dao_tx_ms;
    uint32_t dao_ack_latency_last_ms;
    uint32_t dao_ack_latency_sum_ms;
    uint32_t dao_ack_latency_cnt;

    /* Last snapshot (best-effort) */
    uint16_t last_rank;
    uint8_t  last_version;
    ipv6_addr_t last_pref_parent;
} gnrc_rpl_metrics_t;

extern gnrc_rpl_metrics_t gnrc_rpl_metrics;

/* lifecycle */
void gnrc_rpl_metrics_init(uint32_t period_ms);
void gnrc_rpl_metrics_enable(bool on);

/* periodic print (prints all active instances) */
void gnrc_rpl_metrics_print_all(void);

/* helpers used by hooks */
uint32_t gnrc_rpl_metrics_now_ms(void);

/* optional helpers */
uint32_t gnrc_rpl_metrics_count_ft_entries(kernel_pid_t iface);
