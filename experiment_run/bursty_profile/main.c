#include <stdio.h>
#include <stdlib.h>   /* strtoul, strtod */
#include <stdint.h>
#include <inttypes.h>
#include <errno.h>
#include "shell.h"
#include "msg.h"
#ifdef MODULE_GNRC_RPL_METRICS
#include "net/gnrc/metrics/rpl_metrics.h"
#endif

#ifdef MODULE_GNRC_MAC_METRICS
#include "net/gnrc/metrics/mac_l2_stats.h"
#endif

#ifdef MODULE_GNRC_IPV6_METRICS
#include "net/gnrc/metrics/ipv6_stats.h"
#endif

#include "net/ipv6/addr.h"
#include "net/gnrc/netif.h"
#include "net/gnrc/ipv6.h"

char manual_parent_addr_str[IPV6_ADDR_MAX_STR_LEN] = "";
typedef struct {
    const char *me;
    const char *parent;
} parent_map_t;

/* Example: a,b,c,d -> e ; e -> root */
static const parent_map_t PMAP[] = {
    { "fe80::68e8:3b4c:fda9:270f",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::b834:1f86:5997:7a5",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::d840:3d47:d39:b7bf",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::a4be:5689:ce29:3a61",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::bc91:a39c:2b20:d734",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::ac8b:ee2e:d21f:ce13",    "fe80::5c7f:f326:3b44:17e8"    },

    /* e -> root */
    { "fe80::5c7f:f326:3b44:17e8",    "fe80::dc25:6cc3:d0aa:be80" },
    /* root: no parent => not listed (or parent = NULL) */
};

static void set_manual_parent_from_table(void)
{
    gnrc_netif_t *netif = gnrc_netif_iter(NULL);
    if (!netif) {
        puts("manual-parent: no netif");
        return;
    }

    /* find my link-local address */
    const ipv6_addr_t *my_ll = NULL;
    for (unsigned i = 0; i < CONFIG_GNRC_NETIF_IPV6_ADDRS_NUMOF; i++) {
        const ipv6_addr_t *a = &netif->ipv6.addrs[i];
        // if (a->flags & GNRC_NETIF_IPV6_ADDRS_FLAGS_STATE_VALID) {
            if (ipv6_addr_is_link_local(a)) {
                my_ll = a;
                break;
            }
        // }
    }
    if (!my_ll) {
        puts("manual-parent: no link-local addr");
        return;
    }

    char my_str[IPV6_ADDR_MAX_STR_LEN];
    ipv6_addr_to_str(my_str, my_ll, sizeof(my_str));

    /* lookup parent */
    for (unsigned i = 0; i < (sizeof(PMAP) / sizeof(PMAP[0])); i++) {
        if (strcmp(PMAP[i].me, my_str) == 0) {
            snprintf(manual_parent_addr_str, sizeof(manual_parent_addr_str), "%s", PMAP[i].parent);
            printf("manual-parent: me=%s -> parent=%s\n", my_str, manual_parent_addr_str);
            return;
        }
    }

    /* not in table => no forced parent */
    manual_parent_addr_str[0] = '\0';
    printf("manual-parent: me=%s -> (no forced parent)\n", my_str);
}

#define MAIN_QUEUE_SIZE     (8)
static msg_t _main_msg_queue[MAIN_QUEUE_SIZE];

#define STATE_INTERVAL_MS   (30 * 1000)  
#define INTER_PHASE_MIN     (3)

#ifdef MODULE_GNRC_GOMACH
#include "net/gnrc/gomach/gnrc_gomach_rtconf.h"
#endif
#include "thread.h"
#include "ztimer.h"
static char my_thread_stack[THREAD_STACKSIZE_MAIN + 1024];
static kernel_pid_t my_thread_pid;

/* Mixed traffic profile defaults */
#define CONT_INTERVAL_MS_DEFAULT   (500U)
#define BURST_INTERVAL_MS_DEFAULT  (3U)
#define PHASE_X_MIN_DEFAULT        (5.0)
#define PHASE_Y_MIN_DEFAULT        (5.0)
#define PHASE_Z_MIN_DEFAULT        (5.0)
#define BURST_PERIOD_MS_DEFAULT    (10000U)
#define BURST_PKTS_DEFAULT         (20U)
#define PAYLOAD                    "t"
#define UDP_DST_ADDR               "2001:db8::1"
#define UDP_DST_PORT               "8888"

typedef struct {
    uint32_t c_interval_ms;
    uint32_t b_interval_ms;
    uint32_t x_ms;
    uint32_t y_ms;
    uint32_t z_ms;
    uint32_t burst_period_ms;
    uint32_t burst_pkts;
} mixed_profile_cfg_t;

static mixed_profile_cfg_t g_mix_cfg;

/* Use the application which calls the UDP sender */
extern int udp_cmd(int argc, char **argv);
extern void udp_metrics_init(uint32_t period_ms);


static int _parse_u32(const char *s, uint32_t *out)
{
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, 10);
    if ((errno != 0) || (end == s) || (*end != '\0') || (v > UINT32_MAX)) {
        return -1;
    }
    *out = (uint32_t)v;
    return 0;
}

static int _parse_minutes_to_ms(const char *s, uint32_t *out_ms)
{
    char *end = NULL;
    errno = 0;
    double minutes = strtod(s, &end);
    if ((errno != 0) || (end == s) || (*end != '\0') || (minutes < 0.0)) {
        return -1;
    }

    double ms = minutes * 60.0 * 1000.0;
    if (ms > (double)UINT32_MAX) {
        return -1;
    }

    *out_ms = (uint32_t)(ms + 0.5);
    return 0;
}

static void _run_continuous_phase(uint32_t interval_ms, uint32_t duration_ms)
{
    if ((duration_ms == 0U) || (interval_ms == 0U)) {
        return;
    }

    char T_buf[16];
    char I_buf[16];
    snprintf(T_buf, sizeof(T_buf), "%" PRIu32, duration_ms);
    snprintf(I_buf, sizeof(I_buf), "%" PRIu32, interval_ms);

    char *args[] = {
        (char *)"udp",
        (char *)"window",
        (char *)UDP_DST_ADDR,
        (char *)UDP_DST_PORT,
        (char *)PAYLOAD,
        (char *)"0",
        T_buf,
        I_buf,
        (char *)"0",   /* one-shot window */
    };

    printf("[MIX] continuous phase: interval=%" PRIu32 " ms, duration=%" PRIu32 " ms\n",
           interval_ms, duration_ms);
    udp_cmd(9, args);
}

static void _run_bursty_phase(uint32_t interval_ms, uint32_t duration_ms,
                              uint32_t burst_pkts, uint32_t burst_period_ms)
{
    if ((duration_ms == 0U) || (burst_pkts == 0U)) {
        return;
    }

    if (interval_ms == 0U) {
        interval_ms = 1U;
    }

    char num_buf[16];
    char I_buf[16];
    snprintf(num_buf, sizeof(num_buf), "%" PRIu32, burst_pkts);
    snprintf(I_buf, sizeof(I_buf), "%" PRIu32, interval_ms);

    uint32_t phase_start = ztimer_now(ZTIMER_MSEC);
    uint32_t phase_end = phase_start + duration_ms;
    uint32_t next_burst_ts = phase_start;

    printf("[MIX] bursty phase: %" PRIu32 " pkts/burst, intra-burst interval=%" PRIu32
           " ms, burst period=%" PRIu32 " ms, duration=%" PRIu32 " ms\n",
           burst_pkts, interval_ms, burst_period_ms, duration_ms);

    while ((int32_t)(ztimer_now(ZTIMER_MSEC) - phase_end) < 0) {
        uint32_t now = ztimer_now(ZTIMER_MSEC);
        if ((int32_t)(next_burst_ts - now) > 0) {
            ztimer_sleep(ZTIMER_MSEC, next_burst_ts - now);
        }

        if ((int32_t)(ztimer_now(ZTIMER_MSEC) - phase_end) >= 0) {
            break;
        }

        char *args[] = {
            (char *)"udp",
            (char *)"burst",
            (char *)UDP_DST_ADDR,
            (char *)UDP_DST_PORT,
            (char *)PAYLOAD,
            (char *)"0",
            num_buf,
            I_buf,
            (char *)"0",   /* one-shot burst */
        };

        udp_cmd(9, args);

        if (burst_period_ms == 0U) {
            break;
        }
        next_burst_ts += burst_period_ms;
    }
}

void *cmd_udp_connection(void *arg)
{
    (void)arg;

    _run_continuous_phase(g_mix_cfg.c_interval_ms, g_mix_cfg.x_ms);
    ztimer_sleep(ZTIMER_MSEC, INTER_PHASE_MIN * 60 * 1000U);   /* short gap between phases */
    _run_bursty_phase(g_mix_cfg.b_interval_ms, g_mix_cfg.y_ms,
                      g_mix_cfg.burst_pkts, g_mix_cfg.burst_period_ms);
    ztimer_sleep(ZTIMER_MSEC, INTER_PHASE_MIN * 60 * 1000U);   /* short gap between phases */
    _run_continuous_phase(g_mix_cfg.c_interval_ms, g_mix_cfg.z_ms);

    puts("[MIX] mixed profile completed");
    my_thread_pid = KERNEL_PID_UNDEF;
    return NULL;
}

static int cmd_start(int argc, char **argv)
{
    g_mix_cfg.c_interval_ms  = CONT_INTERVAL_MS_DEFAULT;
    g_mix_cfg.b_interval_ms  = BURST_INTERVAL_MS_DEFAULT;
    g_mix_cfg.x_ms           = (uint32_t)(PHASE_X_MIN_DEFAULT * 60.0 * 1000.0);
    g_mix_cfg.y_ms           = (uint32_t)(PHASE_Y_MIN_DEFAULT * 60.0 * 1000.0);
    g_mix_cfg.z_ms           = (uint32_t)(PHASE_Z_MIN_DEFAULT * 60.0 * 1000.0);
    g_mix_cfg.burst_period_ms = BURST_PERIOD_MS_DEFAULT;
    g_mix_cfg.burst_pkts      = BURST_PKTS_DEFAULT;

    if ((argc != 1) && (argc != 6) && (argc != 8)) {
        puts("usage: start <c_interval_ms> <x_min> <b_interval_ms> <y_min> <z_min> [burst_pkts] [burst_period_ms]");
        puts("example: start 500 5 3 2 5");
        puts("example: start 500 5 3 2 5 20 10000");
        return -1;
    }

    if (argc >= 6) {
        if ((_parse_u32(argv[1], &g_mix_cfg.c_interval_ms) < 0) ||
            (_parse_minutes_to_ms(argv[2], &g_mix_cfg.x_ms) < 0) ||
            (_parse_u32(argv[3], &g_mix_cfg.b_interval_ms) < 0) ||
            (_parse_minutes_to_ms(argv[4], &g_mix_cfg.y_ms) < 0) ||
            (_parse_minutes_to_ms(argv[5], &g_mix_cfg.z_ms) < 0)) {
            puts("ERROR: invalid start arguments");
            return -1;
        }
    }

    if (argc == 8) {
        if ((_parse_u32(argv[6], &g_mix_cfg.burst_pkts) < 0) ||
            (_parse_u32(argv[7], &g_mix_cfg.burst_period_ms) < 0)) {
            puts("ERROR: invalid burst arguments");
            return -1;
        }
    }

    if ((g_mix_cfg.c_interval_ms == 0U) || (g_mix_cfg.b_interval_ms == 0U)) {
        puts("ERROR: intervals must be > 0 ms");
        return -1;
    }

    if (my_thread_pid > KERNEL_PID_UNDEF) {
        puts("udp_conn already running");
        return 0;
    }

    my_thread_pid = thread_create(
        my_thread_stack,
        sizeof(my_thread_stack),
        THREAD_PRIORITY_MAIN - 1,
        THREAD_CREATE_STACKTEST,
        cmd_udp_connection,
        NULL,
        "udp_conn"
    );

    if (my_thread_pid <= KERNEL_PID_UNDEF) {
        puts("ERROR: cannot create udp_conn thread");
        return -1;
    }

    printf("[MIX] started: continuous=%" PRIu32 " ms for %" PRIu32
        " min, bursty=%" PRIu32 " ms for %" PRIu32
        " min, continuous=%" PRIu32 " ms for %" PRIu32
        " min, burst_pkts=%" PRIu32 ", burst_period=%" PRIu32 " ms\n",
        g_mix_cfg.c_interval_ms, g_mix_cfg.x_ms / 60000,
        g_mix_cfg.b_interval_ms, g_mix_cfg.y_ms / 60000,
        g_mix_cfg.c_interval_ms, g_mix_cfg.z_ms / 60000,
        g_mix_cfg.burst_pkts, g_mix_cfg.burst_period_ms);

    return 0;
}

static int cmd_gomach_reconf(int argc, char **argv)
{
    if (argc != 6) {
        puts("usage: gomach_reconf <cp_us> <sf_us> <cp_max_us> <max_alloc_sender_num> <use_tdma>");
        puts("  example: gomach_reconf 15000 300000 45000 11 1");
        return -1;
    }

    uint32_t cp_us     = (uint32_t)strtoul(argv[1], NULL, 10);
    uint32_t sf_us     = (uint32_t)strtoul(argv[2], NULL, 10);
    uint32_t cp_max_us = (uint32_t)strtoul(argv[3], NULL, 10);
    uint32_t max_alloc = (uint32_t)strtoul(argv[4], NULL, 10);
    uint32_t use_tdma  = (uint32_t)strtoul(argv[5], NULL, 10);

    if (max_alloc > 255U || use_tdma > 1U) {
        puts("ERROR: max_alloc_sender_num must be [0..255] and use_tdma must be [0..1]");
        return -1;
    }

    int res = gnrc_gomach_rtconf_set4(cp_us, sf_us, cp_max_us,
                                     (uint8_t)max_alloc, (uint8_t)use_tdma);

    printf("gomach_reconf: res=%d (cp=%" PRIu32 " sf=%" PRIu32 " cp_max=%" PRIu32
           " max_alloc=%u use_tdma=%u)\n",
           res, cp_us, sf_us, cp_max_us, (unsigned)max_alloc, (unsigned)use_tdma);

    return res;
}

static const shell_command_t shell_commands[] = {
    { "start", "mixed profile: c_interval x_min b_interval y_min z_min [burst_pkts] [burst_period_ms]", cmd_start },
    { "udp", "send data over UDP and listen on UDP ports", udp_cmd },
    { "gomach_reconf", "Reconfigure GoMacH: cp sf cp_max max_alloc use_tdma", cmd_gomach_reconf },
    { NULL, NULL, NULL }
};

int main(void)
{
    /* we need a message queue for the thread running the shell in order to
     * receive potentially fast incoming networking packets */
    msg_init_queue(_main_msg_queue, MAIN_QUEUE_SIZE);
    puts("RIOT network stack example application");

#if MANUAL_PARENT
    set_manual_parent_from_table();
#endif

#ifdef MODULE_GNRC_RPL_METRICS
    puts("RIOT RPL periodic stats");
    gnrc_rpl_metrics_init(STATE_INTERVAL_MS); 
#endif

#ifdef MODULE_GNRC_MAC_METRICS
    puts("RIOT MAC/L2 periodic stats");
    mac_l2_stats_init(STATE_INTERVAL_MS);   
#endif

#ifdef MODULE_GNRC_IPV6_METRICS
    puts("RIOT IPv6 periodic stats");
    ipv6_stats_init(STATE_INTERVAL_MS); 
#endif

    puts("RIOT UDP periodic stats");
    udp_metrics_init(STATE_INTERVAL_MS);

    /* start shell */
    puts("All up, running the shell now");
    char line_buf[SHELL_DEFAULT_BUFSIZE];
    shell_run(shell_commands, line_buf, SHELL_DEFAULT_BUFSIZE);

    /* should be never reached */
    return 0;
}
