#include <stdio.h>
#include <string.h>

// #include "net/gnrc/rpl/gnrc_rpl_internal/globals.h"

#include "net/gnrc.h"
#include "net/gnrc/rpl.h"
#include "net/gnrc/ipv6/nib/ft.h"
#include "net/ipv6/addr.h"
#include "kernel_defines.h"
#include "net/gnrc/metrics/rpl_metrics.h"

#if IS_USED(MODULE_ZTIMER_MSEC)
#include "ztimer.h"
#else
#include "xtimer.h"
#endif

#ifdef MODULE_GNRC_RPL_SR
#include "net/gnrc/rpl/sr_table.h"
#endif

#define REDUCED_OUTPUT (1)

/* Thread management */
static kernel_pid_t _metrics_pid = KERNEL_PID_UNDEF;
static char _metrics_stack[THREAD_STACKSIZE_LARGE];

static void *_metrics_thread(void *arg)
{
    (void)arg;

    while (1) {
        if (gnrc_rpl_metrics.enabled && gnrc_rpl_metrics.period_ms) {
            gnrc_rpl_metrics_print_all();
        }

#if IS_USED(MODULE_ZTIMER_MSEC)
        ztimer_sleep(ZTIMER_MSEC, gnrc_rpl_metrics.period_ms);
#else
        xtimer_sleep(gnrc_rpl_metrics.period_ms * US_PER_MS);
#endif
    }

    return NULL;
}
/*******/

gnrc_rpl_metrics_t gnrc_rpl_metrics;

/* add near the globals (e.g., after `gnrc_rpl_metrics_t gnrc_rpl_metrics;`) */

/* ---- Add near your globals ---- */
typedef struct {
    uint32_t tx_dio, rx_dio, tx_dis, rx_dis, tx_dao, rx_dao, tx_dao_ack, rx_dao_ack;
    uint32_t tx_bytes, rx_bytes;
    uint32_t invalid_dio, invalid_dis, invalid_dao, invalid_dao_ack, opt_parse_fail;
    uint32_t joins, parent_switches, trickle_resets, local_repairs, version_updates;
    uint32_t dao_ack_latency_sum_ms, dao_ack_latency_cnt;
} rpl_metrics_snapshot_t;

#if !REDUCED_OUTPUT
static rpl_metrics_snapshot_t _prev_snap;
static uint32_t _prev_t_ms;
static bool _prev_valid;
#endif

static char _addr_str[IPV6_ADDR_MAX_STR_LEN];
uint32_t gnrc_rpl_metrics_now_ms(void)
{
#if IS_USED(MODULE_ZTIMER_MSEC)
    return (uint32_t)ztimer_now(ZTIMER_MSEC);
#else
    return (uint32_t)((xtimer_now_usec64() / US_PER_MS) & UINT32_MAX);
#endif
}

void gnrc_rpl_metrics_enable(bool on)
{
    gnrc_rpl_metrics.enabled = on;
}

void gnrc_rpl_metrics_init(uint32_t period_ms)
{
    memset(&gnrc_rpl_metrics, 0, sizeof(gnrc_rpl_metrics));
    gnrc_rpl_metrics.period_ms = period_ms;
    gnrc_rpl_metrics.enabled = true;

    if (_metrics_pid == KERNEL_PID_UNDEF) {
        _metrics_pid = thread_create(_metrics_stack, sizeof(_metrics_stack),
                                    THREAD_PRIORITY_MAIN - 1,
                                    THREAD_CREATE_STACKTEST,
                                    _metrics_thread, NULL,
                                    "rpl_metrics");
    }

    puts("RPL_METRICS: enabled");

#if REDUCED_OUTPUT
    puts("[RPL]: columns=rank,pref_parent,nparents,ft_entries");
#else
    /* keep old names and add d_* next to each counter */
    puts("[RPL]: columns="
        "t_ms,dt_ms,inst,iface,mop,rank,ver,pref_parent,nparents,ft_entries,sr_entries,"
        "tx_dio,d_tx_dio,rx_dio,d_rx_dio,tx_dis,d_tx_dis,rx_dis,d_rx_dis,"
        "tx_dao,d_tx_dao,rx_dao,d_rx_dao,tx_ack,d_tx_ack,rx_ack,d_rx_ack,"
        "tx_bytes,d_tx_bytes,rx_bytes,d_rx_bytes,"
        "inv_dio,d_inv_dio,inv_dis,d_inv_dis,inv_dao,d_inv_dao,inv_ack,d_inv_ack,opt_fail,d_opt_fail,"
        "joins,d_joins,parent_sw,d_parent_sw,trickle_rst,d_trickle_rst,repairs,d_repairs,ver_upd,d_ver_upd,"
        "daoack_last,daoack_avg,daoack_avg_i");
#endif
}

uint32_t gnrc_rpl_metrics_count_ft_entries(kernel_pid_t iface)
{
    void *state = NULL;
    gnrc_ipv6_nib_ft_t fte;
    uint32_t n = 0;
    while (gnrc_ipv6_nib_ft_iter(NULL, iface, &state, &fte)) {
        n++;
    }
    return n;
}

static uint32_t _count_parents(gnrc_rpl_dodag_t *dodag)
{
    uint32_t n = 0;
    for (gnrc_rpl_parent_t *p = dodag->parents; p; p = p->next) {
        n++;
    }
    return n;
}

void gnrc_rpl_metrics_print_all(void)
{
#if REDUCED_OUTPUT
    for (uint8_t i = 0; i < GNRC_RPL_INSTANCES_NUMOF; i++) {
        gnrc_rpl_instance_t *inst = &gnrc_rpl_instances[i];
        if (inst->state == 0) {
            continue;
        }

        gnrc_rpl_dodag_t *dodag = &inst->dodag;
        ipv6_addr_t pref = {0};
        if (dodag->parents) {
            pref = dodag->parents->addr;
        }
        uint16_t rank = (uint16_t)dodag->my_rank;
        uint32_t nparents = _count_parents(&inst->dodag);
        uint32_t ft_entries = gnrc_rpl_metrics_count_ft_entries(dodag->iface);
        /* prefix + topology */
        printf("RPL_METRICS,%u,%s,%lu,%lu\n",
                rank,
                ipv6_addr_to_str(_addr_str, &pref, sizeof(_addr_str)),
                (unsigned long)nparents, (unsigned long)ft_entries);
    }

    
#else
    uint32_t now = gnrc_rpl_metrics_now_ms();
    uint32_t dt_ms = _prev_valid ? (uint32_t)(now - _prev_t_ms) : 0;

    /* snapshot once per print */
    rpl_metrics_snapshot_t cur = {
        .tx_dio = gnrc_rpl_metrics.tx_dio,
        .rx_dio = gnrc_rpl_metrics.rx_dio,
        .tx_dis = gnrc_rpl_metrics.tx_dis,
        .rx_dis = gnrc_rpl_metrics.rx_dis,
        .tx_dao = gnrc_rpl_metrics.tx_dao,
        .rx_dao = gnrc_rpl_metrics.rx_dao,
        .tx_dao_ack = gnrc_rpl_metrics.tx_dao_ack,
        .rx_dao_ack = gnrc_rpl_metrics.rx_dao_ack,

        .tx_bytes = gnrc_rpl_metrics.tx_bytes,
        .rx_bytes = gnrc_rpl_metrics.rx_bytes,

        .invalid_dio = gnrc_rpl_metrics.invalid_dio,
        .invalid_dis = gnrc_rpl_metrics.invalid_dis,
        .invalid_dao = gnrc_rpl_metrics.invalid_dao,
        .invalid_dao_ack = gnrc_rpl_metrics.invalid_dao_ack,
        .opt_parse_fail = gnrc_rpl_metrics.opt_parse_fail,

        .joins = gnrc_rpl_metrics.joins,
        .parent_switches = gnrc_rpl_metrics.parent_switches,
        .trickle_resets = gnrc_rpl_metrics.trickle_resets,
        .local_repairs = gnrc_rpl_metrics.local_repairs,
        .version_updates = gnrc_rpl_metrics.version_updates,

        .dao_ack_latency_sum_ms = gnrc_rpl_metrics.dao_ack_latency_sum_ms,
        .dao_ack_latency_cnt = gnrc_rpl_metrics.dao_ack_latency_cnt,
    };

    /* deltas (first print => 0) */
#define D(field) (_prev_valid ? (uint32_t)(cur.field - _prev_snap.field) : 0U)

    uint32_t d_tx_dio  = D(tx_dio),      d_rx_dio  = D(rx_dio);
    uint32_t d_tx_dis  = D(tx_dis),      d_rx_dis  = D(rx_dis);
    uint32_t d_tx_dao  = D(tx_dao),      d_rx_dao  = D(rx_dao);
    uint32_t d_tx_ack  = D(tx_dao_ack),  d_rx_ack  = D(rx_dao_ack);

    uint32_t d_tx_bytes = D(tx_bytes),   d_rx_bytes = D(rx_bytes);

    uint32_t d_inv_dio  = D(invalid_dio),      d_inv_dis = D(invalid_dis);
    uint32_t d_inv_dao  = D(invalid_dao),      d_inv_ack = D(invalid_dao_ack);
    uint32_t d_opt_fail = D(opt_parse_fail);

    uint32_t d_joins     = D(joins);
    uint32_t d_parent_sw = D(parent_switches);
    uint32_t d_trickle   = D(trickle_resets);
    uint32_t d_repairs   = D(local_repairs);
    uint32_t d_ver_upd   = D(version_updates);

    uint32_t d_daoack_sum = D(dao_ack_latency_sum_ms);
    uint32_t d_daoack_cnt = D(dao_ack_latency_cnt);

#undef D

    /* keep your existing overall avg too */
    uint32_t daoack_avg = 0;
    if (gnrc_rpl_metrics.dao_ack_latency_cnt) {
        daoack_avg = gnrc_rpl_metrics.dao_ack_latency_sum_ms / gnrc_rpl_metrics.dao_ack_latency_cnt;
    }

    /* interval avg (based on delta sum/cnt) */
    uint32_t daoack_avg_i = d_daoack_cnt ? (d_daoack_sum / d_daoack_cnt) : 0;

    for (uint8_t i = 0; i < GNRC_RPL_INSTANCES_NUMOF; i++) {
        gnrc_rpl_instance_t *inst = &gnrc_rpl_instances[i];
        if (inst->state == 0) {
            continue;
        }

        gnrc_rpl_dodag_t *dodag = &inst->dodag;

        uint16_t rank = (uint16_t)dodag->my_rank;
        uint8_t ver = dodag->version;

        ipv6_addr_t pref = {0};
        if (dodag->parents) {
            pref = dodag->parents->addr;
        }

        uint32_t nparents = _count_parents(&inst->dodag);
        uint32_t ft_entries = gnrc_rpl_metrics_count_ft_entries(dodag->iface);

// #ifdef MODULE_GNRC_RPL_SR
//         uint32_t sr_entries = gnrc_sr_get_num_entries();
// #else
        uint32_t sr_entries = 0;
// #endif

        /* prefix + topology */
        printf("RPL_METRICS,%lu,%lu,%u,%i,%u,%u,%u,%s,%lu,%lu,%lu,",
               (unsigned long)now, (unsigned long)dt_ms,
               (unsigned)i, (int)dodag->iface, (unsigned)inst->mop,
               (unsigned)rank, (unsigned)ver,
               ipv6_addr_to_str(_addr_str, &pref, sizeof(_addr_str)),
               (unsigned long)nparents, (unsigned long)ft_entries, (unsigned long)sr_entries);

        /* tx/rx control: abs,delta pairs */
        printf("%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,",
               (unsigned long)cur.tx_dio,     (unsigned long)d_tx_dio,
               (unsigned long)cur.rx_dio,     (unsigned long)d_rx_dio,
               (unsigned long)cur.tx_dis,     (unsigned long)d_tx_dis,
               (unsigned long)cur.rx_dis,     (unsigned long)d_rx_dis,
               (unsigned long)cur.tx_dao,     (unsigned long)d_tx_dao,
               (unsigned long)cur.rx_dao,     (unsigned long)d_rx_dao,
               (unsigned long)cur.tx_dao_ack, (unsigned long)d_tx_ack,
               (unsigned long)cur.rx_dao_ack, (unsigned long)d_rx_ack);

        /* bytes: abs,delta */
        printf("%lu,%lu,%lu,%lu,",
               (unsigned long)cur.tx_bytes, (unsigned long)d_tx_bytes,
               (unsigned long)cur.rx_bytes, (unsigned long)d_rx_bytes);

        /* invalid/parse: abs,delta */
        printf("%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,",
               (unsigned long)cur.invalid_dio,     (unsigned long)d_inv_dio,
               (unsigned long)cur.invalid_dis,     (unsigned long)d_inv_dis,
               (unsigned long)cur.invalid_dao,     (unsigned long)d_inv_dao,
               (unsigned long)cur.invalid_dao_ack, (unsigned long)d_inv_ack,
               (unsigned long)cur.opt_parse_fail,  (unsigned long)d_opt_fail);

        /* events: abs,delta + daoack */
        printf("%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu\n",
               (unsigned long)cur.joins,           (unsigned long)d_joins,
               (unsigned long)cur.parent_switches, (unsigned long)d_parent_sw,
               (unsigned long)cur.trickle_resets,  (unsigned long)d_trickle,
               (unsigned long)cur.local_repairs,   (unsigned long)d_repairs,
               (unsigned long)cur.version_updates, (unsigned long)d_ver_upd,
               (unsigned long)gnrc_rpl_metrics.dao_ack_latency_last_ms,
               (unsigned long)daoack_avg,
               (unsigned long)daoack_avg_i);
    }

    /* update baseline after printing */
    _prev_snap = cur;
    _prev_t_ms = now;
    _prev_valid = true;
#endif
}
