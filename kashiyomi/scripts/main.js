const baseTitle = document.querySelector("title").getAttribute("data-base")
const nav = document.querySelector("nav")
const aumids = document.querySelector("#aumids")
const versions = document.querySelector("#versions")
const follow = document.querySelector("#follow")
const holder = document.querySelector("#lyrics")
const notice = document.querySelector("#notice")
const source = new EventSource("/events")

let trackTitle = ""

function minify(text) {
    return text.toLowerCase().replace(/\s+/g, "")
}

function setCookie(name, obj) {
    const body = encodeURIComponent(JSON.stringify(obj))
    const age = `; max-age=${60 * 60 * 24 * 400}`
    document.cookie = `${name}=${body}; path=/; samesite=lax` + age
}

function getCookie(name, _default=undefined) {
    for (const cookie of document.cookie.split("; "))
        if (cookie.split("=")[0] === name)
            return JSON.parse(decodeURIComponent(cookie.split("=")[1]))
    return _default
}

function getParam(name, _default=undefined) {
    return (new URLSearchParams(window.location.search)).get(name) 
        ?? getCookie(name, _default)
}

function setParams(push, params) {
    const usp = new URLSearchParams(window.location.search)
    for (const [k, v] of Object.entries(params)) {
        usp.set(k, v)
        setCookie(k, v)
    }
    const newUrl = `${window.location.pathname}?${usp}`
    if (push)
        history.pushState(null, "", newUrl)
    else
        history.replaceState(null, "", newUrl)
}
                
function announceSelectedAumid() {
    const aumid = getParam("aumid")
    if (! aumid) return
    fetch(`/track/${aumid}`).catch(console.error)
}

function resetTrack(title) {
    versions.replaceChildren()
    holder.replaceChildren()
    trackTitle = title
    document.title = (title ? title + " | " : "") + baseTitle
}

function syncInputs() {
    follow.checked = getParam("follow", "1") == "1"

    const aumid = getParam("aumid")
    aumids.querySelectorAll("[type=radio]").forEach(el => {
        if (aumid ===  el.value) el.checked = true
    })
    changeAumid(aumid)
}
                
function changeAumid(aumid, pushHistory=false) {
    setParams(pushHistory, {aumid})
    announceSelectedAumid()
    if (aumid === "Off") resetTrack()
}

function setActiveChild(child, parent) {
    (parent ?? child?.parentNode)?.childNodes?.forEach(
        el => el.classList.remove("active")
    )
    if (child) child.classList.add("active")
}

function scrollToLine(line) {
    if (! line) return
    const rect = line.getBoundingClientRect()
    
    if (rect.bottom >= window.innerHeight) {
        line.scrollIntoView({
            behavior: "smooth",
            block: "start",
            inline: "nearest",
        })
    } else if (rect.top < nav.offsetHeight) {
        line.scrollIntoView({
            behavior: "smooth",
            block: "center",
            inline: "nearest",
        })

    }
}
            
function scrollToActiveLine() {
    scrollToLine(holder.querySelector(".content.active .active"))
}

source.addEventListener("open", announceSelectedAumid)
source.addEventListener("error", console.error)
source.addEventListener("message", message => {
    const event = JSON.parse(message.data)

    if (event.type === "Notice") {
        notice.textContent = event.msg

    } else if (event.type === "SetAumids") {
        aumids.replaceChildren(...event.aumids.map(aumid => {
            const radio = document.createElement("input") 
            radio.setAttribute("type", "radio")
            radio.setAttribute("name", "aumid")
            radio.setAttribute("value", aumid)
            radio.addEventListener("change", ev => {changeAumid(aumid, true)})

            const label = document.createElement("label")
            label.textContent = " " + aumid.replace(/\.[a-z0-9]+$/i, "")
            label.prepend(radio)
            return label
        }))
        syncInputs()

    } else if (event.type === "SetTrack") {
        resetTrack(event.title)

    } else if (event.type === "SetLyrics") {
        const content = document.createElement("div")
        content.classList.add("content")
        if (event.lyrics.is_timed) content.classList.add("timed")
        content.setAttribute("for", event.tab)
        content.setAttribute("lang", event.language)
        content.append(...event.lyrics.lines.map(ln => {
            if (! ln[1]) return document.createElement("br")
            const el = document.createElement("div")
            el.textContent = ln[1]
            return el
        }))
        holder.append(content)

        const btn = document.createElement("button")
        btn.textContent = event.tab || "Default"
        btn.setAttribute("for", event.tab)
        btn.setAttribute("lang", event.tab_name_language)
        btn.onclick = () => {
            setActiveChild(btn)
            setActiveChild(content)
            scrollToActiveLine()
        }
        versions.append(btn)

        if (versions.childElementCount === 1
            || (event.tab && minify(trackTitle).includes(minify(event.tab)))
        ) {
            setActiveChild(content)
            setActiveChild(btn)
            window.scrollTo({ top: 0, behavior: 'smooth' });
        }
    
    } else if (event.type === "SetActiveLine") {
        holder.childNodes.forEach(content => {
            if (content.getAttribute("for") != event.tab) return
            const line = content.childNodes[event.line]
            setActiveChild(line, content)

            if (! content.classList.contains("active")) return
            if (! follow.checked) return
            scrollToActiveLine()
        })
    }
})

follow.addEventListener("change", ev => {
    setParams(false, {follow: ev.target.checked ? "1" : "0"})
    if (! ev.target.checked) return
    scrollToLine(holder.querySelector(".content.active .active"))
})
syncInputs()
window.addEventListener("popstate", syncInputs)
