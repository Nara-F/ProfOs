/* Single ordered OpenGL compute stream, initialized once per Python runner. */
#define _POSIX_C_SOURCE 200809L
#define GL_GLEXT_PROTOTYPES
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GL/glcorearb.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

/* Must match the shader's group width. Each dispatch writes a disjoint slice. */
enum { GROUPS = 128, WIDTH = 64, JOBS = 16 };
static GLuint queries[JOBS];
static uint32_t generation;
static const char *shader =
    "#version 430 core\n"
    "layout(local_size_x=64) in;\n"
    "layout(std430,binding=0) buffer Out { uint value[]; };\n"
    "layout(location=0) uniform uint rounds;\n"
    "layout(location=1) uniform uint slot;\n"
    "layout(location=2) uniform uint nonce;\n"
    "void main() { uint id=gl_GlobalInvocationID.x;"
    " uint x=id+slot+nonce;"
    " for(uint i=0u;i<rounds;i++){ x^=x<<13; x^=x>>17; x^=x<<5; }"
    " value[slot*gl_NumWorkGroups.x*gl_WorkGroupSize.x+id]=x; }";

const char *gpu_init_current(void);

const char *gpu_init(void) {
    EGLDisplay display = eglGetPlatformDisplay(EGL_PLATFORM_SURFACELESS_MESA,
                                                EGL_DEFAULT_DISPLAY, NULL);
    const EGLint config_attrs[] = {EGL_SURFACE_TYPE, EGL_PBUFFER_BIT,
                                    EGL_RENDERABLE_TYPE, EGL_OPENGL_BIT, EGL_NONE};
    const EGLint ctx_attrs[] = {EGL_CONTEXT_MAJOR_VERSION, 4, EGL_CONTEXT_MINOR_VERSION, 3,
                                EGL_CONTEXT_OPENGL_PROFILE_MASK, EGL_CONTEXT_OPENGL_CORE_PROFILE_BIT,
                                EGL_NONE};
    EGLConfig config;
    EGLint count;
    if (!eglInitialize(display, NULL, NULL) || !eglBindAPI(EGL_OPENGL_API) ||
        !eglChooseConfig(display, config_attrs, &config, 1, &count) || count != 1) {
        fprintf(stderr, "EGL display/config unavailable (0x%x)\n", eglGetError());
        return NULL;
    }
    EGLContext ctx = eglCreateContext(display, config, EGL_NO_CONTEXT, ctx_attrs);
    if (ctx == EGL_NO_CONTEXT || !eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, ctx)) {
        fprintf(stderr, "surfaceless OpenGL 4.3 context unavailable (0x%x)\n", eglGetError());
        return NULL;
    }
    return gpu_init_current();
}

const char *gpu_init_current(void) {
    GLuint cs = glCreateShader(GL_COMPUTE_SHADER);
    glShaderSource(cs, 1, &shader, NULL);
    glCompileShader(cs);
    GLuint program = glCreateProgram();
    glAttachShader(program, cs);
    glLinkProgram(program);
    GLint ok = 0, bits = 0;
    glGetProgramiv(program, GL_LINK_STATUS, &ok);
    if (!ok) {
        char log[2048] = {0};
        glGetShaderInfoLog(cs, sizeof(log), NULL, log);
        fprintf(stderr, "compute shader link failed: %s\n", log);
        return NULL;
    }
    glGetQueryiv(GL_TIME_ELAPSED, GL_QUERY_COUNTER_BITS, &bits);
    if (bits < 32) return NULL;
    glUseProgram(program);
    GLuint buffer;
    glGenBuffers(1, &buffer);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, buffer);
    glBufferData(GL_SHADER_STORAGE_BUFFER, JOBS * GROUPS * WIDTH * sizeof(GLuint),
                 NULL, GL_DYNAMIC_COPY);
    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 0, buffer);
    glGenQueries(JOBS, queries);
    glFinish();
    return glGetError() == GL_NO_ERROR ? (const char *)glGetString(GL_RENDERER) : NULL;
}

static uint64_t thread_ns(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &now)) return 0;
    return (uint64_t)now.tv_sec * 1000000000u + now.tv_nsec;
}

static int submit(const uint32_t *rounds, int count, int timed, int barrier, uint64_t *submit_cpu) {
    if (count < 1 || count > JOBS) return -1;
    glUniform1ui(2, ++generation);
    for (int i = 0; i < count; ++i) {
        uint64_t start = timed ? thread_ns() : 0;
        glUniform1ui(0, rounds[i]);
        glUniform1ui(1, i);
        if (timed) glBeginQuery(GL_TIME_ELAPSED, queries[i]);
        glDispatchCompute(GROUPS, 1, 1);
        if (barrier) glMemoryBarrier(GL_SHADER_STORAGE_BARRIER_BIT);
        if (timed) {
            glEndQuery(GL_TIME_ELAPSED);
            uint64_t end = thread_ns();
            if (!start || end < start) return -1;
            submit_cpu[i] = end - start;
        }
    }
    glMemoryBarrier(GL_BUFFER_UPDATE_BARRIER_BIT);
    return 0;
}

/* The host blocks for completion once per batch, before counter sampling. */
int gpu_run(const uint32_t *rounds, int count, int timed, int barrier, uint64_t *submit_cpu) {
    if (submit(rounds, count, timed, barrier, submit_cpu)) return -1;
    glFinish();
    return glGetError() == GL_NO_ERROR ? 0 : -1;
}

/* Verify one lane of every dispatch against a host-computed reference. */
int gpu_read(const uint32_t *rounds, int count, int timed, uint64_t *times) {
    if (count < 1 || count > JOBS) return -1;
    for (int i = 0; i < count; ++i) {
        uint32_t actual = 0, expected = (uint32_t)i + generation;
        for (uint32_t k = 0; k < rounds[i]; ++k) {
            expected ^= expected << 13;
            expected ^= expected >> 17;
            expected ^= expected << 5;
        }
        glGetBufferSubData(GL_SHADER_STORAGE_BUFFER, i * GROUPS * WIDTH * sizeof(actual),
                           sizeof(actual), &actual);
        if (expected != actual) return -1;
        if (timed) {
            GLuint64 elapsed = 0;
            glGetQueryObjectui64v(queries[i], GL_QUERY_RESULT, &elapsed);
            times[i] = elapsed;
        }
    }
    return glGetError() == GL_NO_ERROR ? 0 : -1;
}

/* Two independent clients use a post-flush rendezvous to check whether both
   batches were outstanding. Pending fences do not imply parallel execution. */
static GLsync batch_fence;
int gpu_start_async(const uint32_t *rounds, int count) {
    if (batch_fence || submit(rounds, count, 0, 0, NULL)) return -1;
    batch_fence = glFenceSync(GL_SYNC_GPU_COMMANDS_COMPLETE, 0);
    glFlush();
    return batch_fence && glGetError() == GL_NO_ERROR ? 0 : -1;
}

int gpu_pending(void) {
    if (!batch_fence) return -1;
    GLenum status = glClientWaitSync(batch_fence, 0, 0);
    if (status == GL_TIMEOUT_EXPIRED) return 1;
    if (status == GL_ALREADY_SIGNALED || status == GL_CONDITION_SATISFIED) return 0;
    return -1;
}

int gpu_finish_async(void) {
    if (!batch_fence) return -1;
    glFinish();
    glDeleteSync(batch_fence);
    batch_fence = NULL;
    return glGetError() == GL_NO_ERROR ? 0 : -1;
}
