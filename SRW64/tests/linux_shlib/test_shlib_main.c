/*
 * Test program for the recompiled shared library (linked with the original library,
 * runs with the original or the recompiled library)
 */

#include <stdio.h>
#include <stdlib.h>
#include <pthread.h>

typedef int (*operation)(int, int);

extern int shlib_counter;
extern const char shlib_name[];
extern __thread int shlib_tls_exported;
int shlib_constructed(void);
int shlib_apply(const char *name, int a, int b);
operation shlib_get_operation(int index);
const char *shlib_classify(int value);
int shlib_callback(int (*callback)(int), int count);
int shlib_tls_step(void);
const char *shlib_tls_text(void);
int shlib_format(char *buffer, size_t size, const char *format, ...);

static int square(int value)
{
    return value * value;
}

static void *thread_main(void *arg)
{
    int index, last;

    (void)arg;
    last = 0;
    for (index = 0; index < 3; index++) last = shlib_tls_step();
    printf("thread: tls %d %s exported %d\n", last, shlib_tls_text(), shlib_tls_exported);
    return NULL;
}

int main(int argc, char *argv[])
{
    char buffer[128];
    pthread_t thread;
    int index;

    (void)argv;
    printf("name %s constructed %d counter %d\n", shlib_name, shlib_constructed(), shlib_counter);
    printf("apply %d %d %d %d %d\n", shlib_apply("add", 7, 5), shlib_apply("sub", 7, 5), shlib_apply("mul", 7, 5), shlib_apply("xor", 7, 5), shlib_apply("nop", 7, 5));
    for (index = 0; index < 4; index++) printf("operation %d: %d\n", index, shlib_get_operation(index)(12, 3));
    for (index = 0; index < 10; index++) printf("%s ", shlib_classify(index - 1 + argc));
    printf("\ncallback %d\n", shlib_callback(square, 10));
    printf("main: tls %d %s exported %d\n", shlib_tls_step(), shlib_tls_text(), shlib_tls_exported);
    if (pthread_create(&thread, NULL, thread_main, NULL) == 0) pthread_join(thread, NULL);
    printf("main: tls %d %s exported %d\n", shlib_tls_step(), shlib_tls_text(), shlib_tls_exported);
    shlib_format(buffer, sizeof(buffer), "%s-%d-%.3f-%c", "fmt", 123, 2.5, 'x');
    printf("format %s counter %d\n", buffer, shlib_counter);
    return 0;
}
