"""The index's HTTP server: http.server's, with `charset=utf-8` on text types, so that reports (`report.md`, logs,
TSV) with non-ASCII characters (Δ, ±, µ) read correctly in a browser, as GitHub Pages serves them.

  python -m perflab.httpd <port> <directory>
"""
import functools, http.server, os, sys

TEXT = ("text/", "application/json", "application/javascript")
# a request for a file that may well not exist (the index's polls of a job's live files): absent, it is a 204, not a
# 404, so the polls stay out of the browser's console
OPTIONAL = "X-Perflab-Optional"


class Handler(http.server.SimpleHTTPRequestHandler):
    def guess_type(self, path):
        t = super().guess_type(path)
        if t == "text/markdown":  # browsers download it rather than show it (the table link of a compare page: a blank pane)
            t = "text/plain"
        return f"{t}; charset=utf-8" if t.startswith(TEXT) and "charset" not in t else t

    def log_message(self, *args):
        pass

    def send_head(self):
        if self.headers.get(OPTIONAL) and not os.path.exists(self.translate_path(self.path)):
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
