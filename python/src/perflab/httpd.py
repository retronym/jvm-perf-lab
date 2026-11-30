"""The index's HTTP server: http.server's, with `charset=utf-8` on text types, so that reports (`report.md`, logs,
TSV) with non-ASCII characters (Δ, ±, µ) read correctly in a browser, as GitHub Pages serves them.

  python -m perflab.httpd <port> <directory>
"""
import functools, http.server, os, sys

TEXT = ("text/", "application/json", "application/javascript")
# the files a job writes only while it runs, which the index polls: absent is the usual state, not an error
LIVE_STATE = {"running.json", "loadgate.json", "build.json"}


def absent_live_state(local):
    """Whether `local` is a live-state file that does not exist: served as 204, so the index's polls stay out of the console."""
    return os.path.basename(local) in LIVE_STATE and not os.path.exists(local)


class Handler(http.server.SimpleHTTPRequestHandler):
    def guess_type(self, path):
        t = super().guess_type(path)
        if t == "text/markdown":  # browsers download it rather than show it (the table link of a compare page: a blank pane)
            t = "text/plain"
        return f"{t}; charset=utf-8" if t.startswith(TEXT) and "charset" not in t else t

    def log_message(self, *args):
        pass

    def send_head(self):
        if absent_live_state(self.translate_path(self.path)):
            self.send_response(204)
            self.end_headers()
            return None
        return super().send_head()


def main(argv):
    port, directory = int(argv[0]), argv[1]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Handler, directory=directory))
    server.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1:])
