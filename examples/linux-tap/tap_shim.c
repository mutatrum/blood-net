#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <poll.h>
#include <stdint.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

int32_t blood_tap_open(const uint8_t *name, size_t len) {
    int fd = open("/dev/net/tun", O_RDWR | O_NONBLOCK);
    if (fd < 0) return -1;

    struct ifreq ifr;
    memset(&ifr, 0, sizeof(ifr));
    ifr.ifr_flags = IFF_TAP | IFF_NO_PI;
    if (name != NULL && len > 0) {
        size_t copy_len = (len < IFNAMSIZ - 1) ? len : (IFNAMSIZ - 1);
        memcpy(ifr.ifr_name, name, copy_len);
        ifr.ifr_name[copy_len] = '\0';
    }

    if (ioctl(fd, TUNSETIFF, (void *)&ifr) < 0) {
        close(fd);
        return -1;
    }
    return (int32_t)fd;
}

int64_t blood_tap_read(int32_t fd, uint8_t *dst, size_t len) {
    if (dst == NULL || len == 0) return 0;
    ssize_t n = read(fd, dst, len);
    if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) return 0;
        return -1;
    }
    return (int64_t)n;
}

int64_t blood_tap_write(int32_t fd, const uint8_t *src, size_t len) {
    if (src == NULL || len == 0) return 0;
    ssize_t n = write(fd, src, len);
    if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) return 0;
        return -1;
    }
    return (int64_t)n;
}

int32_t blood_tap_poll(int32_t fd, int32_t timeout_ms) {
    struct pollfd pfd;
    pfd.fd = fd;
    pfd.events = POLLIN;
    pfd.revents = 0;
    int r = poll(&pfd, 1, timeout_ms);
    return (r > 0) ? 1 : 0;
}

void blood_tap_close(int32_t fd) {
    if (fd >= 0) close(fd);
}

uint64_t blood_tap_now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}
