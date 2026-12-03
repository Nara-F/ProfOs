/* Mesa 25.2 radeonsi uses end-of-frame flushes to start/stop SQTT.
   A 1x1 unmapped X11 drawable supplies two frame boundaries for the same shader. */
#define _POSIX_C_SOURCE 200809L
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GL/gl.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

const char *gpu_init_current(void);
int gpu_run(const uint32_t *, int, int, int, uint64_t *);
int gpu_read(const uint32_t *, int, int, uint64_t *);

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    Display *x = XOpenDisplay(NULL);
    if (!x) { fprintf(stderr, "X display unavailable\n"); return 1; }
    EGLDisplay d = eglGetPlatformDisplay(EGL_PLATFORM_X11_EXT, x, NULL);
    const EGLint config_attrs[] = {EGL_SURFACE_TYPE, EGL_WINDOW_BIT,
                                   EGL_RENDERABLE_TYPE, EGL_OPENGL_BIT, EGL_NONE};
    const EGLint ctx_attrs[] = {EGL_CONTEXT_MAJOR_VERSION, 4, EGL_CONTEXT_MINOR_VERSION, 3,
                                EGL_CONTEXT_OPENGL_PROFILE_MASK, EGL_CONTEXT_OPENGL_CORE_PROFILE_BIT,
                                EGL_NONE};
    EGLConfig config;
    EGLint n, visual_id;
    if (!eglInitialize(d, NULL, NULL) || !eglBindAPI(EGL_OPENGL_API) ||
        !eglChooseConfig(d, config_attrs, &config, 1, &n) || n != 1 ||
        !eglGetConfigAttrib(d, config, EGL_NATIVE_VISUAL_ID, &visual_id)) return 1;
    XVisualInfo match = {.visualid = visual_id};
    XVisualInfo *vi = XGetVisualInfo(x, VisualIDMask, &match, &n);
    if (!vi) return 1;
    Window root = RootWindow(x, vi->screen);
    XSetWindowAttributes wa = {.colormap = XCreateColormap(x, root, vi->visual, AllocNone)};
    Window w = XCreateWindow(x, root, 0, 0, 1, 1, 0, vi->depth, InputOutput, vi->visual,
                             CWColormap | CWBorderPixel, &wa);
    EGLSurface surface = eglCreateWindowSurface(d, config, w, NULL);
    EGLContext ctx = eglCreateContext(d, config, EGL_NO_CONTEXT, ctx_attrs);
    if (!eglMakeCurrent(d, surface, surface, ctx) || !surface || !ctx) return 1;
    const char *renderer = gpu_init_current();
    if (!renderer || !strstr(renderer, "radeonsi")) return 1;

    uint32_t rounds[16];
    for (int i = 0; i < 16; i++) rounds[i] = i % 2 ? 16384 : 2048;
    if (gpu_run(rounds, 16, 0, 0, NULL) || gpu_read(rounds, 16, 0, NULL)) return 1;
    glClear(GL_COLOR_BUFFER_BIT);
    FILE *trigger = fopen(argv[1], "wx");
    if (!trigger || fclose(trigger) || !eglSwapBuffers(d, surface)) return 1;
    if (gpu_run(rounds, 16, 0, 0, NULL)) return 1;
    glClear(GL_COLOR_BUFFER_BIT);
    if (!eglSwapBuffers(d, surface) || gpu_read(rounds, 16, 0, NULL)) return 1;
    puts(renderer);
    return 0;
}
