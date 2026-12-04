/*
 * Test shared library for recompilation of Linux shared libraries (SRW64 shared library mode):
 * exported functions and data, function pointers in data (relative relocations), calls of imported
 * functions (PLT), callbacks from the program, local dynamic TLS (module ID filled at initialization),
 * exported TLS variable (initial exec), constructor and destructor, switch (jump table), varargs
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>

int shlib_counter = 10;
const char shlib_name[] = "test_shlib";
__thread int shlib_tls_exported __attribute__((tls_model("initial-exec"))) = 7;

static __thread int tls_local = 3;
static __thread char tls_text[32];
static int constructed;

typedef int (*operation)(int, int);

static int op_add(int a, int b) { return a + b; }
static int op_sub(int a, int b) { return a - b; }
static int op_mul(int a, int b) { return a * b; }
static int op_xor(int a, int b) { return a ^ b; }

static const struct {
    const char *name;
    operation func;
} operations[] = {
    { "add", op_add },
    { "sub", op_sub },
    { "mul", op_mul },
    { "xor", op_xor },
};

__attribute__((constructor)) static void shlib_init(void)
{
    constructed = 42;
}

__attribute__((destructor)) static void shlib_fini(void)
{
    printf("shlib destructor %d\n", constructed);
    fflush(stdout);
}

int shlib_constructed(void)
{
    return constructed;
}

int shlib_apply(const char *name, int a, int b)
{
    unsigned int index;

    for (index = 0; index < sizeof(operations) / sizeof(operations[0]); index++)
    {
        if (strcmp(operations[index].name, name) == 0) return operations[index].func(a, b);
    }
    return -1;
}

operation shlib_get_operation(int index)
{
    return operations[index & 3].func;
}

const char *shlib_classify(int value)
{
    switch (value)
    {
        case 0: return "zero";
        case 1: return "one";
        case 2: return "two";
        case 3: return "three";
        case 4: return "four";
        case 5: return "five";
        case 6: return "six";
        case 7: return "seven";
        default: return "many";
    }
}

int shlib_callback(int (*callback)(int), int count)
{
    int sum, index;

    sum = 0;
    for (index = 0; index < count; index++) sum += callback(index);
    return sum;
}

int shlib_tls_step(void)
{
    tls_local += 2;
    snprintf(tls_text, sizeof(tls_text), "tls %d", tls_local);
    shlib_tls_exported++;
    return tls_local;
}

const char *shlib_tls_text(void)
{
    return tls_text;
}

int shlib_format(char *buffer, size_t size, const char *format, ...)
{
    va_list ap;
    int result;

    va_start(ap, format);
    result = vsnprintf(buffer, size, format, ap);
    va_end(ap);
    shlib_counter++;
    return result;
}
