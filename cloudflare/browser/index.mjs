import puppeteer from "@cloudflare/puppeteer";
import {makeWorker} from "./resolver.mjs";

export default makeWorker((binding, options) => puppeteer.launch(binding, options));
