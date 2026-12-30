/*
 * This software may be used and distributed according to the terms of the
 * GNU General Public License version 2.
 *
 * Isolate the last component of a path during repeated header searches.
 * Pass the base/ directories of the Git and EdenFS checkouts, respectively.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum { rounds = 20, probes = 5000 };

static long long now_ns(void) {
  struct timespec ts;
  if (clock_gettime(CLOCK_MONOTONIC_RAW, &ts)) {
    perror("clock_gettime");
    exit(1);
  }
  return ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static void probe(int dir, int missing) {
  struct stat st;
  const char *path = missing ? "benchmark_missing_header.h" : "BUILD.gn";
  int rc = fstatat(dir, path, &st, 0);
  if (missing ? (rc != -1 || errno != ENOENT) : (rc != 0 || !S_ISREG(st.st_mode))) {
    fprintf(stderr, "Unexpected result for %s\n", path);
    exit(1);
  }
}

int main(int argc, char **argv) {
  if (argc != 3) {
    fprintf(stderr, "Usage: %s GIT_SRC/base EDEN_SRC/base\n", argv[0]);
    return 2;
  }
  int dirs[2];
  for (int i = 0; i < 2; ++i) {
    dirs[i] = open(argv[i + 1], O_PATH | O_DIRECTORY);
    if (dirs[i] == -1) {
      perror(argv[i + 1]);
      return 1;
    }
    probe(dirs[i], 0);
    probe(dirs[i], 1);
  }

  puts("round,client,path,probes,elapsed_ns");
  for (int round = 0; round < rounds; ++round) {
    // Rotate all four cases through each position equally often.
    for (int pos = 0; pos < 4; ++pos) {
      int trial = (pos + round) % 4;
      int client = trial / 2;
      int missing = trial % 2;
      long long start = now_ns();
      for (int n = 0; n < probes; ++n) {
        probe(dirs[client], missing);
      }
      long long elapsed = now_ns() - start;
      printf("%d,%s,%s,%d,%lld\n", round + 1, client ? "eden" : "git",
             missing ? "missing" : "existing", probes, elapsed);
    }
  }
  close(dirs[0]);
  close(dirs[1]);
  return 0;
}
