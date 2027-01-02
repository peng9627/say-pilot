import { readFileSync } from "node:fs";
import { renderChat } from "../src/ui.js";

const read = name => readFileSync(new URL("../../desktop-ui/chat/" + name, import.meta.url), "utf8");
const template = read("index.html");
const scripts = Array.from(template.matchAll(/<script src="([^"]+)"><\/script>/g), match => read(match[1]));
export const APP_HTML = renderChat(template, read("chat.css"), ...scripts);
