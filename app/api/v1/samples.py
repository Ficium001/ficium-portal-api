"""The same call in five languages, for the reference. Each sample runs as it stands, with the key
in FICIUM_KEY (tests/test_reference.py runs those whose language is installed)."""
from __future__ import annotations

import json
import pprint
from collections.abc import Callable
from textwrap import indent
from typing import Any

KEY = "FICIUM_KEY"
Headers = dict[str, str]


def _json(body: Any) -> str:
    return json.dumps(body, indent=2, ensure_ascii=False)


def _curl(method: str, url: str, headers: Headers, body: Any) -> str:
    lines = [f'curl "{url}"' if method == "GET" else f'curl -X {method} "{url}"', f'-H "Authorization: Bearer ${KEY}"']
    lines += [f'-H "{k}: {v}"' for k, v in headers.items()]
    if body is not None:
        quoted = _json(body).replace("'", "'\\''")
        lines += ['-H "Content-Type: application/json"', f"-d '{quoted}'"]
    return " \\\n  ".join(lines)


def _python(method: str, url: str, headers: Headers, body: Any) -> str:
    more = "".join(f', "{k}": "{v}"' for k, v in headers.items())
    sent = pprint.pformat(body, sort_dicts=False, width=90)
    return "\n".join([
        "import os", "import requests", "",
        "answer = requests.request(",
        f'    "{method}", "{url}",',
        f"    headers={{\"Authorization\": f\"Bearer {{os.environ['{KEY}']}}\"{more}}},",
        *([f"    json={indent(sent, ' ' * 9).lstrip()},"] if body is not None else []),
        "    timeout=30,", ")", "print(answer.status_code, answer.json())"])


def _node(method: str, url: str, headers: Headers, body: Any) -> str:
    said = [f"    Authorization: `Bearer ${{process.env.{KEY}}}`,"]
    said += [f'    "{k}": "{v}",' for k, v in headers.items()]
    if body is not None:
        said.append('    "Content-Type": "application/json",')
    return "\n".join([
        f'const answer = await fetch("{url}", {{', f'  method: "{method}",', "  headers: {", *said, "  },",
        *([f"  body: JSON.stringify({indent(_json(body), '  ').lstrip()}),"] if body is not None else []),
        "});", "console.log(answer.status, await answer.json());"])


def _java(method: str, url: str, headers: Headers, body: Any) -> str:
    said = [f'            .header("{k}", "{v}")' for k, v in headers.items()]
    publisher = "HttpRequest.BodyPublishers.noBody()"
    if body is not None:
        said.append('            .header("Content-Type", "application/json")')
        # A text block reads backslashes, so the ones JSON needs are doubled.
        publisher = ('HttpRequest.BodyPublishers.ofString("""\n'
                     + indent(_json(body).replace("\\", "\\\\"), " " * 16) + '\n                """)')
    return "\n".join([
        "import java.net.URI;", "import java.net.http.*;", "",
        "public class Sample {", "    public static void main(String[] args) throws Exception {",
        f'        var request = HttpRequest.newBuilder(URI.create("{url}"))',
        f'            .header("Authorization", "Bearer " + System.getenv("{KEY}"))', *said,
        f'            .method("{method}", {publisher})', "            .build();",
        "        var answer = HttpClient.newHttpClient()",
        "            .send(request, HttpResponse.BodyHandlers.ofString());",
        '        System.out.println(answer.statusCode() + " " + answer.body());', "    }", "}"])


def _csharp(method: str, url: str, headers: Headers, body: Any) -> str:
    said = [f'request.Headers.Add("{k}", "{v}");' for k, v in headers.items()]
    if body is not None:
        said += ['request.Content = new StringContent("""', indent(_json(body), "    "),
                 '    """, System.Text.Encoding.UTF8, "application/json");']
    return "\n".join([
        "using var http = new HttpClient();",
        f'using var request = new HttpRequestMessage(new HttpMethod("{method}"),', f'    "{url}");',
        f'request.Headers.Add("Authorization", "Bearer " + Environment.GetEnvironmentVariable("{KEY}"));',
        *said, "using var answer = await http.SendAsync(request);",
        'Console.WriteLine($"{(int)answer.StatusCode} {await answer.Content.ReadAsStringAsync()}");'])


# name on the tab -> (Pygments lexer, builder)
LANGUAGES: dict[str, tuple[str, Callable[[str, str, Headers, Any], str]]] = {
    "curl": ("bash", _curl), "Python": ("python", _python), "Node.js": ("javascript", _node),
    "Java": ("java", _java), "C#": ("csharp", _csharp),
}
