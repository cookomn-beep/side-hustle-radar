import os, pty, select, sys, time, json
cmd = sys.argv[1]
out = sys.argv[2]
pid, fd = pty.fork()
if pid == 0:
    os.environ["COLUMNS"] = "110"; os.environ["LINES"] = "34"
    os.environ["TERM"] = "xterm-256color"
    os.execvp("bash", ["bash", "-c", cmd])
events = []
t0 = time.time()
while True:
    r, _, _ = select.select([fd], [], [], 0.5)
    if fd in r:
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        events.append([round(time.time() - t0, 3), data.decode("utf-8", "replace")])
    else:
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
            if done:
                break
        except ChildProcessError:
            break
json.dump(events, open(out, "w"))
print("recorded", len(events), "chunks", round(time.time()-t0,1), "s")
