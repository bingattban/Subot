"""Gradio entrypoint. ZeroGPU functions are registered before polling starts."""
import os
import tempfile
import logging
# spaces must be imported before torch or any CUDA-touching dependencies.
try:
    import spaces
except ImportError:
    spaces = None
import gradio as gr
from zero_gpu import ZeroGPUClient, build_worker


def run():
    enabled = os.getenv('USE_ZERO_GPU','0') == '1'
    token = os.getenv('SUBOT_HF_TOKEN','').strip()
    space_id = os.getenv('SPACE_ID','').strip()
    with tempfile.TemporaryDirectory(prefix='subot-gpu-private-') as root:
        adapter = None
        worker = None
        if spaces is not None:
            try:
                candidate = ZeroGPUClient(root,space_id,token) if enabled else None
            except ValueError:
                candidate = None
            worker, ready = build_worker(spaces,candidate is not None,root)
            if ready:
                adapter = candidate
        # The poller imports after ZeroGPU registers CUDA emulation.
        from app import main
        from handlers import subtitle_service
        subtitle_service.zero_gpu = adapter
        if enabled and adapter is None:
            logging.warning('ZeroGPU unavailable; using CPU')
        with gr.Blocks() as demo:
            gr.Markdown('# Subot\nواجهة الاستضافة فقط. إرسال الفيديوهات واستلام الترجمات عبر Telegram.\n'
                        'محرك التفريغ: CPU مع ZeroGPU اختياري عند توفره.')
            if worker is not None:
                ticket = gr.Textbox(visible=False)
                language = gr.Textbox(visible=False)
                beam = gr.Number(value=5,visible=False)
                result = gr.JSON(visible=False)
                button = gr.Button('Internal ASR',visible=False)
                button.click(worker,[ticket,language,beam],result,api_name='subot_asr',
                             api_visibility='undocumented',concurrency_limit=1)
        demo.queue().launch(server_name='0.0.0.0',server_port=7860,prevent_thread_lock=True,
                            share=False,blocked_paths=[root])
        main(serve_web=False)


if __name__ == '__main__':
    run()
