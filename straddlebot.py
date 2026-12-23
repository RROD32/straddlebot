"""US-listed options straddles using Yahoo Finance."""

import asyncio
import os
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import discord
import pandas_market_calendars as calendars
import yfinance as yf
from discord import app_commands


NEW_YORK = ZoneInfo("America/New_York")
US_SESSIONS = calendars.get_calendar("NYSE")
CENT = Decimal("0.01")


def money(value):
    return f"${value.quantize(CENT, rounding=ROUND_HALF_UP):,.2f}"


def session_status(now):
    schedule = US_SESSIONS.schedule(start_date=now.date(), end_date=now.date())
    if schedule.empty:
        return False, True
    session = schedule.iloc[0]
    return session["market_open"] <= now < session["market_close"], now >= session["market_close"]


def choose_expiration(expirations, requested, today, session_ended):
    if requested is None:
        first = today + timedelta(days=int(session_ended))
        if expiration := next((item for item in expirations if item >= first), None):
            return expiration
        raise ValueError("Yahoo Finance has no upcoming expirations for that symbol.")

    try:
        if requested.isascii() and requested.isdecimal():
            expiration = today + timedelta(days=int(requested))
        else:
            expiration = date.fromisoformat(requested)
    except (ValueError, OverflowError):
        raise ValueError("Enter an expiration as YYYY-MM-DD or days from today.") from None

    if expiration not in expirations or expiration < today or (expiration == today and session_ended):
        available = [item for item in expirations if item > today or (item == today and not session_ended)]
        nearest = sorted(available, key=lambda item: (abs(item - expiration), item))[:3]
        dates = ", ".join(item.isoformat() for item in nearest) or "none"
        raise ValueError(f"No available chain for {expiration}. Nearest listed dates: {dates}.")
    return expiration


def get_straddle(symbol, requested, now):
    ticker = yf.Ticker(symbol)
    intraday, session_ended = session_status(now)
    expirations = sorted(date.fromisoformat(item) for item in ticker.options)
    expiration = choose_expiration(expirations, requested, now.date(), session_ended)
    bars = ticker.history(
        period="5d", interval="1m" if intraday else "1d", prepost=False, auto_adjust=False
    )
    closes = bars["Close"].dropna()
    if closes.empty:
        raise ValueError("Yahoo Finance returned no underlying prices.")
    if intraday and closes.index[-1].tz_convert(NEW_YORK).date() != now.date():
        raise ValueError("Yahoo Finance has no underlying price for today's regular session yet.")
    spot = Decimal(str(closes.iloc[-1]))
    if not spot.is_finite() or spot <= 0:
        raise ValueError("Yahoo Finance returned an invalid underlying price.")

    chain = ticker.option_chain(expiration.isoformat())
    calls = {Decimal(str(row.strike)): row for row in chain.calls.itertuples()}
    puts = {Decimal(str(row.strike)): row for row in chain.puts.itertuples()}
    strikes = [strike for strike in calls.keys() & puts.keys() if strike.is_finite() and strike > 0]
    if not strikes:
        raise ValueError("Yahoo Finance returned no strikes with both a call and a put.")
    strike = min(strikes, key=lambda value: (abs(value - spot), -value))
    call, put = calls[strike], puts[strike]
    quotes = [Decimal(str(value)) for value in (call.bid, call.ask, put.bid, put.ask)]
    spot_label = "Spot" if intraday else "Regular close"
    header = f"**{symbol} · {expiration} expiration · {spot_label} {money(spot)} · ATM strike {money(strike)}**"
    if any(not value.is_finite() or value <= 0 for value in quotes):
        return f"{header}\nStraddle unavailable: one or both legs lack a two-sided quote."
    call_bid, call_ask, put_bid, put_ask = quotes
    if call_bid > call_ask or put_bid > put_ask:
        return f"{header}\nStraddle unavailable: Yahoo Finance returned a crossed quote."
    bid = call_bid + put_bid
    ask = call_ask + put_ask
    midpoint = (bid + ask) / 2
    note = "" if intraday else " · Yahoo chain snapshot, close unverified"
    return f"{header}\nStraddle midpoint **{money(midpoint)}** · Bid {money(bid)} · Ask {money(ask)}{note}"


class StraddleBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        synced = await self.tree.sync()
        print(f"Synced {len(synced)} slash command(s).")

    async def on_ready(self):
        print(f"Logged in as {self.user}")


bot = StraddleBot()


@bot.tree.command(name="s", description="Get the ATM straddle price for a US ticker.")
@app_commands.describe(ticker="Yahoo Finance ticker, e.g. AAPL", expiration="Date YYYY-MM-DD or days from today")
async def straddle(interaction: discord.Interaction, ticker: str, expiration: str | None = None):
    symbol = ticker.strip().upper()
    if not symbol or len(symbol) > 20 or any(
        char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789^.-" for char in symbol
    ):
        await interaction.response.send_message("Enter a valid Yahoo Finance ticker.", ephemeral=True)
        return

    await interaction.response.defer()
    try:
        result = await asyncio.to_thread(
            get_straddle, symbol, expiration.strip() if expiration is not None else None, datetime.now(NEW_YORK)
        )
    except ValueError as exc:
        result = str(exc)
    except Exception as exc:
        print(f"Yahoo Finance error for {symbol}: {exc}")
        result = "Could not retrieve the underlying price or options chain from Yahoo Finance."

    await interaction.followup.send(result)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_TOKEN before starting the bot.")
    bot.run(token)
