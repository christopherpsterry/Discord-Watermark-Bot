from __future__ import annotations

import asyncio
import io
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont, ImageSequence, UnidentifiedImageError


URL_PATTERN = re.compile(r"(https?://[^\s<>()]+)", re.IGNORECASE)
VALID_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
]


class ImageInputError(Exception):
    """Raised for bad user-supplied image inputs."""


class WatermarkProcessingError(Exception):
    """Raised for processing failures that should be user-visible."""


class BunnyAPIError(Exception):
    """Raised when the bunnies.io API request fails."""


@dataclass(frozen=True)
class Settings:
    token: str
    max_image_bytes: int
    download_timeout_sec: float
    max_gif_frames: int
    max_total_pixels: int
    test_guild_id: int | None


def load_settings() -> Settings:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN is required.")

    test_guild_raw = os.getenv("TEST_GUILD_ID", "").strip()
    test_guild_id = int(test_guild_raw) if test_guild_raw else None

    return Settings(
        token=token,
        max_image_bytes=int(os.getenv("MAX_IMAGE_BYTES", "20971520")),
        download_timeout_sec=float(os.getenv("DOWNLOAD_TIMEOUT_SEC", "20")),
        max_gif_frames=int(os.getenv("MAX_GIF_FRAMES", "120")),
        max_total_pixels=int(os.getenv("MAX_TOTAL_PIXELS", "120000000")),
        test_guild_id=test_guild_id,
    )


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def sanitize_brand_text(text: str, fallback_name: str) -> str:
    candidate = " ".join((text or "").strip().split())
    if not candidate:
        candidate = f"@{fallback_name}"
    return candidate[:48]


def make_output_filename(source_name: str | None, ext: str) -> str:
    stem = "watermarked_image"
    if source_name:
        stem = Path(source_name).stem
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._")
    if not safe:
        safe = "watermarked_image"
    return f"{safe}_wm.{ext}"


def extract_urls(text: str | None) -> list[str]:
    if not text:
        return []
    return URL_PATTERN.findall(text)


def looks_like_image_filename(filename: str | None) -> bool:
    if not filename:
        return False
    return Path(filename).suffix.lower() in VALID_IMAGE_EXTENSIONS


def attachment_is_image(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()
    if content_type.startswith("image/"):
        return True
    return looks_like_image_filename(attachment.filename)


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def build_avatar_icon(avatar_bytes: bytes, avatar_size: int) -> Image.Image:
    with Image.open(io.BytesIO(avatar_bytes)) as avatar_source:
        avatar = avatar_source.convert("RGBA")
    avatar = avatar.resize((avatar_size, avatar_size), Image.Resampling.LANCZOS)

    mask = Image.new("L", (avatar_size, avatar_size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.ellipse((0, 0, avatar_size - 1, avatar_size - 1), fill=255)

    rounded = Image.new("RGBA", (avatar_size, avatar_size), (0, 0, 0, 0))
    rounded.paste(avatar, (0, 0), mask)

    border_width = max(1, avatar_size // 16)
    border_draw = ImageDraw.Draw(rounded)
    inset = border_width // 2
    border_draw.ellipse(
        (inset, inset, avatar_size - inset - 1, avatar_size - inset - 1),
        outline=(255, 255, 255, 210),
        width=border_width,
    )

    return rounded


def build_watermark_tile(
    frame_size: tuple[int, int],
    avatar_bytes: bytes,
    brand_text: str,
    opacity_percent: int,
) -> Image.Image:
    width, height = frame_size
    min_side = min(width, height)

    avatar_size = max(26, int(min_side * 0.06))
    text_size = max(14, int(avatar_size * 0.42))
    padding_x = max(10, avatar_size // 4)
    padding_y = max(8, avatar_size // 5)
    gap = max(8, avatar_size // 6)
    corner_radius = max(10, avatar_size // 2)

    avatar_icon = build_avatar_icon(avatar_bytes, avatar_size)
    font = load_font(text_size)

    probe = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    probe_draw = ImageDraw.Draw(probe)
    text_box = probe_draw.textbbox((0, 0), brand_text, font=font)
    text_width = text_box[2] - text_box[0]
    text_height = text_box[3] - text_box[1]

    tile_width = padding_x * 2 + avatar_size + gap + text_width
    tile_height = max(avatar_size, text_height) + padding_y * 2

    tile = Image.new("RGBA", (tile_width, tile_height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(tile)
    draw.rounded_rectangle(
        (0, 0, tile_width - 1, tile_height - 1),
        radius=corner_radius,
        fill=(0, 0, 0, 112),
    )

    avatar_y = (tile_height - avatar_size) // 2
    tile.alpha_composite(avatar_icon, (padding_x, avatar_y))

    text_x = padding_x + avatar_size + gap
    text_y = (tile_height - text_height) // 2 - text_box[1]
    draw.text(
        (text_x, text_y),
        brand_text,
        font=font,
        fill=(255, 255, 255, 235),
    )

    opacity_percent = clamp(opacity_percent, 5, 90)
    alpha = tile.getchannel("A")
    alpha = alpha.point(lambda p: int(p * (opacity_percent / 100)))
    tile.putalpha(alpha)
    return tile


def build_overlay(
    size: tuple[int, int],
    tile: Image.Image,
    density: int,
    angle: int = -28,
) -> Image.Image:
    width, height = size
    rotated = tile.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC)
    tile_w, tile_h = rotated.size

    density = clamp(density, 1, 5)
    step_x_multiplier = 2.2 - (density * 0.25)
    step_y_multiplier = 2.0 - (density * 0.20)
    step_x = max(tile_w // 2, int(tile_w * step_x_multiplier))
    step_y = max(tile_h // 2, int(tile_h * step_y_multiplier))

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    row = 0
    for y in range(-tile_h, height + tile_h, step_y):
        row_shift = step_x // 2 if row % 2 else 0
        for x in range(-tile_w, width + tile_w, step_x):
            overlay.alpha_composite(rotated, (x + row_shift, y))
        row += 1
    return overlay


def apply_overlay_to_frame(frame: Image.Image, overlay: Image.Image) -> Image.Image:
    frame_rgba = frame.convert("RGBA")
    return Image.alpha_composite(frame_rgba, overlay)


def watermark_static_image(
    source: Image.Image,
    overlay: Image.Image,
) -> tuple[bytes, str]:
    result = apply_overlay_to_frame(source, overlay)
    output = io.BytesIO()

    source_format = (source.format or "").upper()
    if source_format in {"JPEG", "JPG"}:
        result.convert("RGB").save(output, format="JPEG", quality=92, optimize=True)
        return output.getvalue(), "jpg"

    if source_format == "WEBP":
        result.save(output, format="WEBP", quality=90, method=6)
        return output.getvalue(), "webp"

    result.save(output, format="PNG", optimize=True)
    return output.getvalue(), "png"


def watermark_gif_image(
    source: Image.Image,
    overlay: Image.Image,
    max_frames: int,
    max_total_pixels: int,
) -> tuple[bytes, str]:
    frames: list[Image.Image] = []
    durations: list[int] = []
    total_pixels = 0

    for index, frame in enumerate(ImageSequence.Iterator(source)):
        if index >= max_frames:
            raise WatermarkProcessingError(
                f"This GIF has too many frames ({index + 1}). Limit is {max_frames}."
            )

        total_pixels += frame.width * frame.height
        if total_pixels > max_total_pixels:
            raise WatermarkProcessingError(
                "This animation is too large to process safely on this bot."
            )

        processed = apply_overlay_to_frame(frame, overlay).convert(
            "P", palette=Image.Palette.ADAPTIVE
        )
        frames.append(processed)
        durations.append(frame.info.get("duration", source.info.get("duration", 40)))

    if not frames:
        raise WatermarkProcessingError("Could not process this GIF.")

    output = io.BytesIO()
    frames[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=source.info.get("loop", 0),
        disposal=2,
        optimize=False,
    )
    return output.getvalue(), "gif"


def watermark_image_bytes(
    image_bytes: bytes,
    avatar_bytes: bytes,
    brand_text: str,
    opacity_percent: int,
    density: int,
    max_frames: int,
    max_total_pixels: int,
) -> tuple[bytes, str]:
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            tile = build_watermark_tile(
                source.size, avatar_bytes, brand_text, opacity_percent
            )
            overlay = build_overlay(source.size, tile, density)

            source_format = (source.format or "").upper()
            if source_format == "GIF" and getattr(source, "is_animated", False):
                return watermark_gif_image(
                    source=source,
                    overlay=overlay,
                    max_frames=max_frames,
                    max_total_pixels=max_total_pixels,
                )

            return watermark_static_image(source, overlay)
    except UnidentifiedImageError as exc:
        raise ImageInputError("That input is not a valid image.") from exc


def assert_valid_image_bytes(image_bytes: bytes) -> None:
    try:
        with Image.open(io.BytesIO(image_bytes)) as probe:
            probe.verify()
    except Exception as exc:
        raise ImageInputError("Could not decode image bytes.") from exc


def get_unique_urls(urls: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        trimmed = url.strip()
        if not trimmed:
            continue
        if trimmed in seen:
            continue
        seen.add(trimmed)
        result.append(trimmed)
    return result


async def read_image_from_attachment(
    attachment: discord.Attachment,
    max_image_bytes: int,
) -> tuple[bytes, str]:
    if not attachment_is_image(attachment):
        raise ImageInputError("Attachment is not an image.")
    if attachment.size and attachment.size > max_image_bytes:
        raise ImageInputError(
            f"Attachment is too large ({attachment.size} bytes). Limit is {max_image_bytes} bytes."
        )

    data = await attachment.read(use_cached=True)
    if len(data) > max_image_bytes:
        raise ImageInputError(
            f"Attachment is too large ({len(data)} bytes). Limit is {max_image_bytes} bytes."
        )

    assert_valid_image_bytes(data)
    return data, attachment.filename


def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ImageInputError("Only http/https URLs are allowed.")
    return url


async def read_image_from_url(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_image_bytes: int,
    timeout_sec: float,
) -> tuple[bytes, str]:
    url = normalize_url(url)
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    final_url = url

    try:
        async with session.get(url, timeout=timeout, allow_redirects=True) as response:
            final_url = str(response.url)
            if response.status >= 400:
                raise ImageInputError(f"URL returned HTTP {response.status}.")

            content_length = response.headers.get("Content-Length")
            content_length_value: int | None = None
            if content_length:
                try:
                    content_length_value = int(content_length)
                except ValueError:
                    content_length_value = None
            if content_length_value and content_length_value > max_image_bytes:
                raise ImageInputError(
                    f"URL image is too large ({content_length} bytes). Limit is {max_image_bytes} bytes."
                )

            content_type = (response.headers.get("Content-Type") or "").split(";")[0].lower()
            if content_type and not content_type.startswith("image/"):
                raise ImageInputError(
                    f"URL does not point to an image (Content-Type: {content_type})."
                )

            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > max_image_bytes:
                    raise ImageInputError(
                        f"URL image exceeded max size of {max_image_bytes} bytes."
                    )
    except asyncio.TimeoutError as exc:
        raise ImageInputError("Timed out while downloading the image URL.") from exc
    except aiohttp.ClientError as exc:
        raise ImageInputError("Could not download the image URL.") from exc

    image_bytes = bytes(data)
    assert_valid_image_bytes(image_bytes)

    parsed = urlparse(final_url)
    filename = Path(parsed.path).name or "url_image"
    if not looks_like_image_filename(filename):
        filename = f"{filename}.png"
    return image_bytes, filename


async def resolve_image_from_message(
    message: discord.Message,
    session: aiohttp.ClientSession,
    settings: Settings,
) -> tuple[bytes, str]:
    for attachment in message.attachments:
        if attachment_is_image(attachment):
            return await read_image_from_attachment(
                attachment=attachment,
                max_image_bytes=settings.max_image_bytes,
            )

    urls: list[str] = []
    urls.extend(extract_urls(message.content))
    for embed in message.embeds:
        if embed.url:
            urls.append(embed.url)
        if embed.image and embed.image.url:
            urls.append(embed.image.url)
        if embed.thumbnail and embed.thumbnail.url:
            urls.append(embed.thumbnail.url)

    for candidate in get_unique_urls(urls):
        try:
            return await read_image_from_url(
                session=session,
                url=candidate,
                max_image_bytes=settings.max_image_bytes,
                timeout_sec=settings.download_timeout_sec,
            )
        except ImageInputError:
            continue

    raise ImageInputError(
        "No usable image found in that message. Add an image attachment or direct image URL."
    )


async def fetch_random_bunny_gif(
    session: aiohttp.ClientSession,
    timeout_sec: float,
) -> str:
    endpoint = "https://api.bunnies.io/v2/loop/random/?media=gif"
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    try:
        async with session.get(endpoint, timeout=timeout, allow_redirects=True) as response:
            if response.status >= 400:
                raise BunnyAPIError(f"bunnies.io returned HTTP {response.status}.")
            payload = await response.json(content_type=None)
    except asyncio.TimeoutError as exc:
        raise BunnyAPIError("Timed out while requesting bunnies.io.") from exc
    except aiohttp.ClientError as exc:
        raise BunnyAPIError("Network error while requesting bunnies.io.") from exc
    except ValueError as exc:
        raise BunnyAPIError("bunnies.io returned invalid JSON.") from exc

    if not isinstance(payload, dict):
        raise BunnyAPIError("bunnies.io returned an unexpected response format.")

    media = payload.get("media")
    if not isinstance(media, dict):
        raise BunnyAPIError("bunnies.io response did not include media fields.")

    gif_url = media.get("gif")
    if not isinstance(gif_url, str) or not gif_url.strip():
        raise BunnyAPIError("bunnies.io response did not include a GIF URL.")
    return normalize_url(gif_url.strip())


class WatermarkBot(commands.Bot):
    def __init__(self, settings: Settings):
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(command_prefix=commands.when_mentioned_or("!"), intents=intents)
        self.settings = settings
        self.http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.settings.download_timeout_sec),
            headers={"User-Agent": "watermark-discord-bot/1.0"},
        )

        if self.settings.test_guild_id:
            guild = discord.Object(id=self.settings.test_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logging.info("Synced %d command(s) to TEST_GUILD_ID=%d.", len(synced), guild.id)
        else:
            synced = await self.tree.sync()
            logging.info("Synced %d global command(s).", len(synced))

    async def close(self) -> None:
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()


def build_bot(settings: Settings) -> WatermarkBot:
    bot = WatermarkBot(settings)

    @bot.event
    async def on_ready() -> None:
        if not bot.user:
            return
        logging.info("Logged in as %s (%s)", bot.user, bot.user.id)

    @bot.tree.command(name="watermark", description="Apply a subtle tiled watermark to an image.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        image="Image attachment (PNG/JPG/GIF/WebP)",
        url="Direct image URL (http/https)",
        brand_user="User whose avatar/username will be used in the watermark",
        text="Override watermark text (defaults to @brand_user)",
        opacity="Opacity percent from 10 to 45 (default: 18)",
        density="How many repeated marks: 1 light, 5 dense",
        ephemeral="Only you can see the result",
    )
    async def watermark(
        interaction: discord.Interaction,
        image: discord.Attachment | None = None,
        url: str | None = None,
        brand_user: discord.User | discord.Member | None = None,
        text: str | None = None,
        opacity: app_commands.Range[int, 10, 45] = 18,
        density: app_commands.Range[int, 1, 5] = 3,
        ephemeral: bool = False,
    ) -> None:
        if image is None and not url:
            await interaction.response.send_message(
                "Provide either `image` or `url`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=ephemeral)

        if bot.http_session is None:
            await interaction.followup.send("HTTP session was not initialized.", ephemeral=True)
            return

        try:
            if image is not None:
                image_bytes, source_name = await read_image_from_attachment(
                    attachment=image,
                    max_image_bytes=settings.max_image_bytes,
                )
            else:
                image_bytes, source_name = await read_image_from_url(
                    session=bot.http_session,
                    url=url or "",
                    max_image_bytes=settings.max_image_bytes,
                    timeout_sec=settings.download_timeout_sec,
                )

            marker_user = brand_user or interaction.user
            avatar_asset = marker_user.display_avatar.replace(size=256, format="png")
            avatar_bytes = await avatar_asset.read()
            brand_text = sanitize_brand_text(text or "", marker_user.display_name)

            out_bytes, out_ext = await asyncio.to_thread(
                watermark_image_bytes,
                image_bytes,
                avatar_bytes,
                brand_text,
                int(opacity),
                int(density),
                settings.max_gif_frames,
                settings.max_total_pixels,
            )
            output_name = make_output_filename(source_name, out_ext)

            await interaction.followup.send(
                content=f"Applied watermark: `{brand_text}`",
                file=discord.File(io.BytesIO(out_bytes), filename=output_name),
                ephemeral=ephemeral,
            )
        except (ImageInputError, WatermarkProcessingError) as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception:
            logging.exception("Unexpected failure while running /watermark")
            await interaction.followup.send(
                "Unexpected error while processing the image.",
                ephemeral=True,
            )

    @bot.tree.context_menu(name="Watermark Message Image")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def watermark_message_image(
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)

        if bot.http_session is None:
            await interaction.followup.send("HTTP session was not initialized.", ephemeral=True)
            return

        try:
            image_bytes, source_name = await resolve_image_from_message(
                message=message,
                session=bot.http_session,
                settings=settings,
            )

            avatar_bytes = await interaction.user.display_avatar.replace(size=256, format="png").read()
            brand_text = sanitize_brand_text("", interaction.user.display_name)
            out_bytes, out_ext = await asyncio.to_thread(
                watermark_image_bytes,
                image_bytes,
                avatar_bytes,
                brand_text,
                18,
                3,
                settings.max_gif_frames,
                settings.max_total_pixels,
            )
            output_name = make_output_filename(source_name, out_ext)

            await interaction.followup.send(
                content=f"Applied watermark: `{brand_text}`",
                file=discord.File(io.BytesIO(out_bytes), filename=output_name),
                ephemeral=True,
            )
        except (ImageInputError, WatermarkProcessingError) as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception:
            logging.exception("Unexpected failure while running context menu watermark")
            await interaction.followup.send(
                "Unexpected error while processing that message.",
                ephemeral=True,
            )

    @bot.tree.command(name="bunny", description="Get a random bunny GIF.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(ephemeral="Only you can see the result")
    async def bunny(interaction: discord.Interaction, ephemeral: bool = False) -> None:
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)

        if bot.http_session is None:
            await interaction.followup.send("HTTP session was not initialized.", ephemeral=True)
            return

        try:
            gif_url = await fetch_random_bunny_gif(
                session=bot.http_session,
                timeout_sec=settings.download_timeout_sec,
            )
            embed = discord.Embed(title="Random Bunny GIF")
            embed.set_image(url=gif_url)
            embed.set_footer(text="Source: bunnies.io")
            await interaction.followup.send(content=gif_url, embed=embed, ephemeral=ephemeral)
        except BunnyAPIError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception:
            logging.exception("Unexpected failure while running /bunny")
            await interaction.followup.send(
                "Unexpected error while requesting a bunny GIF.",
                ephemeral=True,
            )

    return bot


def main() -> None:
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    bot = build_bot(settings)
    bot.run(settings.token, log_handler=None)


if __name__ == "__main__":
    main()
