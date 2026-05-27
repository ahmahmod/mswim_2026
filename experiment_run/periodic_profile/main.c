#include <stdio.h>
#include <stdlib.h>   /* strtoul */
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
    { "fe80::d840:3d47:d39:b7bf",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::a4be:5689:ce29:3a61",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::bc91:a39c:2b20:d734",    "fe80::5c7f:f326:3b44:17e8"    },
    { "fe80::ac8b:ee2e:d21f:ce13",    "fe80::5c7f:f326:3b44:17e8"    },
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


#ifdef MODULE_GNRC_GOMACH
#include "net/gnrc/gomach/gnrc_gomach_rtconf.h"
#endif
#include "thread.h"
static char my_thread_stack[THREAD_STACKSIZE_MAIN];
static kernel_pid_t my_thread_pid;

/* UDP overload connection parameters */ 
#define WINDOW_SIZE_MS "5000"
#define TIMEOUT_MS    "5000"
#define INTERVAL_MS    2000
#define PAYLOAD    "t"

/*Use the application which call the udp send FC*/
extern int udp_cmd(int argc, char **argv);

void *cmd_udp_connection(void *arg)
{
    /* interval passed in as thread arg */
    uint32_t interval_ms = (uint32_t)(uintptr_t)arg;

    /* format interval once as string for udp_cmd */
    char I_buf[12];
    snprintf(I_buf, sizeof(I_buf), "%" PRIu32, interval_ms);

    /* defaults */
    const char *addr   = "2001:db8::1";
    const char *port   = "8888";
    const char *data   = PAYLOAD;
    const char *t0     = "0";
    const char *T      = TIMEOUT_MS;
    const char *window = WINDOW_SIZE_MS;

    /* your NODE_ID switch stays the same, but DO NOT set I in the cases */

    char *args[] = {
        (char *)"udp",
        (char *)"window",
        (char *)addr,
        (char *)port,
        (char *)data,
        (char *)t0,
        (char *)T,
        (char *)I_buf,   /* <-- interval from start argument */
        (char *)window,
    };

    udp_cmd(9, args);

    /* allow future restarts */
    my_thread_pid = KERNEL_PID_UNDEF;
    return NULL;
}

static int cmd_start(int argc, char **argv)
{
    /* Optional: start [interval_ms] */
    uint32_t interval_ms = INTERVAL_MS;  /* default if not provided */

    if (argc >= 2) {
        uint32_t v = (uint32_t)strtoul(argv[1], NULL, 10);
        if (v < 50 || v > 60000) {
            puts("usage: start [interval_ms]\n  interval_ms must be in [50..60000]");
            return -1;
        }
        interval_ms = v;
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
        (void *)(uintptr_t)interval_ms,  /* <-- pass interval here */
        "udp_conn"
    );

    if (my_thread_pid <= KERNEL_PID_UNDEF) {
        puts("ERROR: cannot create udp_conn thread");
        return -1;
    }

    // printf("udp_conn started with pid=%d (interval=%" PRIu32 " ms)\n", my_thread_pid, interval_ms);
    return 0;
}
#if USE_FC
int cmd_hook_trigger(int argc, char **argv)
{
    if (argc < 2) {
        printf("usage: %s <HOOK_TRIGGER>\n", argv[0]);
        return -1;
    }

    int hook_trigger = atoi(argv[1]);   
    uint64_t ctx = 5;
    int64_t vm_res = 0;  

    int res = f12r_hook_execute(hook_trigger, &ctx, sizeof(ctx), &vm_res);
    
    printf("Hook: %d is triggered, VM RESULT = %d, res = %d \n", hook_trigger, (int)vm_res, res);
    return 0;
}
#endif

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
    { "start", "start UDP connection thread (usage: start [interval_ms])", cmd_start },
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
