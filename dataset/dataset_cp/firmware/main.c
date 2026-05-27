/*
 * Copyright (C) 2015 Freie Universität Berlin
 *
 * This file is subject to the terms and conditions of the GNU Lesser
 * General Public License v2.1. See the file LICENSE in the top level
 * directory for more details.
 */

/**
 * @ingroup     examples
 * @{
 *
 * @file
 * @brief       Example application for demonstrating the RIOT network stack
 *
 * @author      Hauke Petersen <hauke.petersen@fu-berlin.de>
 *
 * @}
 */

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
// #include "net/gnrc/rpl.h"


#define USE_SW_CSMA (0)
#if USE_SW_CSMA
#include "net/csma_sender.h"
/* This header is “internal”, but it’s the correct way to lock before touching netif fields */
#include "net/gnrc/netif/internal.h"   /* gnrc_netif_acquire()/release() */  /* :contentReference[oaicite:5]{index=5} */
#endif

#define MAIN_QUEUE_SIZE     (8)
static msg_t _main_msg_queue[MAIN_QUEUE_SIZE];

#define STATE_INTERVAL_MS   (30 * 1000)  

#if USE_FC && USE_GOMACH
#include "fc_hook.h"
#include "fc_array.h"

#include "blob/vfs/listen_send_beacon/listen_send_beacon.bin.h"
#include "blob/vfs/listen_wait_beacon/listen_wait_beacon.bin.h"
#include "blob/vfs/vtdma_init/vtdma_init.bin.h"
#include "blob/vfs/gomach_vtdma/gomach_vtdma.bin.h"
#include "blob/vfs/gomach_vtdma_end/gomach_vtdma_end.bin.h" 
#include "blob/vfs/t2k_wait_beacon/t2k_wait_beacon.bin.h"
#include "blob/vfs/t2k_trans_in_slots/t2k_trans_in_slots.bin.h"
#include "blob/vfs/t2k_wait_feedback_vtdma/t2k_wait_feedback_vtdma.bin.h"
#include "blob/vfs/reconfig_gomach/reconfig_gomach.bin.h"
#endif

#ifdef MODULE_GNRC_GOMACH
#include "net/gnrc/gomach/gnrc_gomach_rtconf.h"
#endif
#include "thread.h"
static char my_thread_stack[THREAD_STACKSIZE_MAIN + 1024];
static kernel_pid_t my_thread_pid;

/* UDP overload connection parameters */ 
#ifndef APP_BURST_PERIOD_MS
#define APP_BURST_PERIOD_MS 15000U
#endif

#ifndef APP_BURST_PKTS
#define APP_BURST_PKTS 15U
#endif

#ifndef APP_BURST_INTERVAL_MS
#define APP_BURST_INTERVAL_MS 3U
#endif

#define BURST_PERIOD_MS APP_BURST_PERIOD_MS
#define BURST_PKTS      APP_BURST_PKTS
#define INTERVAL_MS     APP_BURST_INTERVAL_MS
#define PAYLOAD         "t"

/*Use the application which call the udp send FC*/
extern int udp_cmd(int argc, char **argv);
extern void udp_metrics_init(uint32_t period_ms);

void *cmd_udp_connection(void *arg)
{
    /* interval between packets inside each burst, passed by `start <v_ms>` */
    uint32_t interval_ms = (uint32_t)(uintptr_t)arg;

    char I_buf[12];
    char num_buf[12];
    char period_buf[12];

    snprintf(I_buf, sizeof(I_buf), "%" PRIu32, interval_ms);
    snprintf(num_buf, sizeof(num_buf), "%u", (unsigned)BURST_PKTS);
    snprintf(period_buf, sizeof(period_buf), "%u", (unsigned)BURST_PERIOD_MS);

    /* defaults */
    const char *addr   = "2001:db8::1";
    const char *port   = "8888";
    const char *data   = PAYLOAD;
    const char *t0     = "0";
    const char *num    = num_buf;
    const char *period = period_buf;

    char *args[] = {
        (char *)"udp",
        (char *)"burst",
        (char *)addr,
        (char *)port,
        (char *)data,
        (char *)t0,
        (char *)num,
        (char *)I_buf,
        (char *)period,
    };

    udp_cmd(9, args);

    /* allow future restarts */
    my_thread_pid = KERNEL_PID_UNDEF;
    return NULL;
}

static int cmd_start(int argc, char **argv)
{
    /* Optional: start [interval_ms] where interval_ms = spacing between the 6 packets in each burst */
    uint32_t interval_ms = INTERVAL_MS;  /* default if not provided */

    if (argc >= 2) {
        uint32_t v = (uint32_t)strtoul(argv[1], NULL, 10);
        // if (v < 50 || v > 60000) {
        //     puts("usage: start [interval_ms]\n  interval_ms = spacing between burst packets, must be in [50..60000]");
        //     return -1;
        // }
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

    // printf("udp_conn started with pid=%d (burst interval=%" PRIu32 " ms, 6 packets every 30000 ms)\n", my_thread_pid, interval_ms);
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
    #if USE_FC
    { "trigger", "Trigger a Hook", cmd_hook_trigger },
    #endif
    { NULL, NULL, NULL }
};

#if USE_SW_CSMA
static void enable_sw_csma_on_all_ifaces(void)
{
    gnrc_netif_t *netif = NULL;
    netopt_enable_t dis = NETOPT_DISABLE;   /* :contentReference[oaicite:6]{index=6} */

    while ((netif = gnrc_netif_iter(netif))) {
        /* 1) Disable hardware/driver CSMA (and AUTOCCA if set) */
        (void)gnrc_netapi_set(netif->pid, NETOPT_CSMA, 0, &dis, sizeof(dis));
        (void)gnrc_netapi_set(netif->pid, NETOPT_AUTOCCA, 0, &dis, sizeof(dis));

        /* 2) Enable GNRC software CSMA/CA sender */
        gnrc_netif_acquire(netif);
        netif->mac.mac_info |= GNRC_NETIF_MAC_INFO_CSMA_ENABLED;

        /* Optional: start from default config, then tweak */
        netif->mac.csma_conf = CSMA_SENDER_CONF_DEFAULT;  /* :contentReference[oaicite:7]{index=7} */
        /* e.g. netif->mac.csma_conf.max_backoffs = 4; etc. */

        gnrc_netif_release(netif);
    }
}
#endif

int main(void)
{
    /* we need a message queue for the thread running the shell in order to
     * receive potentially fast incoming networking packets */
    msg_init_queue(_main_msg_queue, MAIN_QUEUE_SIZE);
    puts("RIOT network stack example application");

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

#if 0
#if USE_FC && USE_GOMACH
        bool install = true;
        /* for the thread running the shell */
        printf("Initializing the array with capacity %u...\n", MAX_BPF_VMS);

        if (fc_array_init(MAX_BPF_VMS) < 0) {
            printf("Failed to initialize the array.\n");
            return -1;
        }

        fc_array_vm_install(0, FC_HOOK_GOMACH_SEND_BEACON, -1, (uint8_t *) &listen_send_beacon_bin, \
                            sizeof(listen_send_beacon_bin), false, false, install);
        fc_array_vm_install(1, FC_HOOK_GOMACH_WAIT_BEACON_TX, -1, (uint8_t *) &listen_wait_beacon_bin, \
                            sizeof(listen_wait_beacon_bin), false, false, install);
        fc_array_vm_install(2, FC_HOOK_GOMACH_VTDMA_INIT, -1, (uint8_t *) &vtdma_init_bin, \
                            sizeof(vtdma_init_bin), false, false, install);
        fc_array_vm_install(3, FC_HOOK_GOMACH_VTDMA, -1, (uint8_t *) &gomach_vtdma_bin, \
                            sizeof(gomach_vtdma_bin), false, false, install);
        fc_array_vm_install(4, FC_HOOK_GOMACH_VTDMA_END, -1, (uint8_t *) &gomach_vtdma_end_bin, \
                            sizeof(gomach_vtdma_end_bin), false, false, install);
        fc_array_vm_install(5, FC_HOOK_GOMACH_T2K_WAIT_BEACON, -1, (uint8_t *) &t2k_wait_beacon_bin, \
                            sizeof(t2k_wait_beacon_bin), false, false, install);
        fc_array_vm_install(6, FC_HOOK_GOMACH_T2K_VTDMA_TRANS, -1, (uint8_t *) &t2k_trans_in_slots_bin, \
                            sizeof(t2k_trans_in_slots_bin), false, false, install);
        fc_array_vm_install(7, FC_HOOK_GOMACH_T2K_WAIT_VTDMA_FEEDBACK, -1, (uint8_t *) &t2k_wait_feedback_vtdma_bin, \
                            sizeof(t2k_wait_feedback_vtdma_bin), false, false, install);

        /* Gomach Reconf VF */
        fc_array_vm_install(8, FC_HOOK_TRIGGER_FC, -1, (uint8_t *) &reconfig_gomach_bin, \
                            sizeof(reconfig_gomach_bin), false, false, install); // Trigger = 5

        check_hook();
#endif
#endif

#if USE_SW_CSMA
    enable_sw_csma_on_all_ifaces();
#endif

    // Gomach parametres values
    printf("CP_DURATION_US: %u\n", CONFIG_GNRC_GOMACH_CP_DURATION_US);
    printf("SUPERFRAME_US: %u\n", CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US);
    printf("CP_DURATION_MAX_US: %u\n", GNRC_GOMACH_CP_DURATION_MAX_US);
    printf("MAX_ALLOC_SENDER_NUM: %u\n", CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM);

    /* start shell */
    puts("All up, running the shell now");
    char line_buf[SHELL_DEFAULT_BUFSIZE];
    shell_run(shell_commands, line_buf, SHELL_DEFAULT_BUFSIZE);

    /* should be never reached */
    return 0;
}
