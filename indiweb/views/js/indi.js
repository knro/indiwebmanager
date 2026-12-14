// Requests from the web UI carry this header: the server then takes the profile
// settings and driver list as sent, instead of merging them as it does for KStars.
var WEBUI_HEADERS = { "X-Indiweb-Source": "webui" };

// A driver label may carry the source it runs from, e.g. "ZWO CCD [flatpak-stable]"
var SOURCE_TAG_RE = /^(.+?)\s+\[(system|flatpak-stable|flatpak-master)\]$/;

// Driver source of the current profile
var driverSource = "system";

// Startup function
$(function ()
{
    $('[data-toggle="tooltip"]').tooltip();

    loadDriverSources(loadCurrentProfileDrivers);
    getStatus();

    $("#drivers_list").change(function ()
    {
        var name = $("#profiles option:selected").text();
        saveProfileDrivers(name, true);
    });

    $("#remote_drivers").change(function ()
    {
        var name = $("#profiles option:selected").text();
        saveProfileDrivers(name, true);
    });

    $("#driver_source").change(onDriverSourceChange);
});

function parseLabel(label, defaultSource)
{
    var match = SOURCE_TAG_RE.exec(label);
    if (match)
        return { base: match[1], source: match[2] };
    return { base: label, source: defaultSource };
}

function saveProfile()
{
    var options = profiles.options;
    var name = options[options.selectedIndex].value;
    // Remove any extra spaces
    name = name.trim();

    var url = "api/profiles/" + name;

    //console.log(url)

    $.ajax({
        type: 'POST',
        url: encodeURI(url),
        success: function ()
        {
            //console.log("add new a profile " + name);
            saveProfileInfo(function ()
            {
                saveProfileDrivers(name);
            });
        },
        error: function ()
        {
            alert('error add new  profile failed');
        }
    });
}

function saveProfileInfo(callback)
{
    var options = profiles.options;
    var name = options[options.selectedIndex].value;
    console.log(name);
    var port = $("#profile_port").val();
    console.log(port);
    var autostart = ($('#profile_auto_start').is(':checked')) ? 1 : 0;
    var autoconnect = ($('#profile_auto_connect').is(':checked')) ? 1 : 0;
    var url = "api/profiles/" + name;

    var profileInfo = {
        "port": port,
        "autostart": autostart,
        "autoconnect": autoconnect,
    };
    // Only choose a driver source when there is a choice: a profile without one
    // can still get it from KStars.
    if ($("#driver_source_group").is(":visible"))
        profileInfo["driver_source"] = $("#driver_source").val() || driverSource;
    profileInfo = JSON.stringify(profileInfo);
    console.log("Profile info " + profileInfo);

    $.ajax({
        type: 'PUT',
        url: encodeURI(url),
        data: profileInfo,
        headers: WEBUI_HEADERS,
        contentType: "application/json; charset=utf-8",
        success: function ()
        {
            if (typeof (callback) === 'function') callback();
        },
        error: function ()
        {
            alert('error failed to save profile settings');
        }
    });
}

function saveProfileDrivers(profile, silent)
{

    if (typeof (silent) === 'undefined') silent = false;

    var url = "api/profiles/" + profile + "/drivers";
    var drivers = [];

    $("#drivers_list :selected").each(function (i, sel)
    {
        drivers.push({
            "label": $(sel).val()
        });
    });

    // Check for remote drivers
    var remote = $("#remote_drivers").val();
    if (remote)
    {
        drivers.push({
            "remote": remote
        });
        console.log({
            "remote": remote
        });
    }

    drivers = JSON.stringify(drivers);

    $.ajax({
        type: 'POST',
        url: encodeURI(url),
        data: drivers,
        headers: WEBUI_HEADERS,
        contentType: "application/json; charset=utf-8",
        success: function ()
        {
            if (silent === false)
                $("#notify_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Profile ' + profile + ' saved.</div>');
        },
        error: function ()
        {
            alert('error failed to add drivers to profile');
        }
    });
}

// Fill the driver source selector; it is only shown when there is a choice
function loadDriverSources(callback)
{
    $.getJSON("api/server/driver-sources", function (sources)
    {
        var select = $("#driver_source");
        select.empty();
        $.each(sources, function (i, source)
        {
            select.append($("<option>").val(source.id).text(source.name));
        });
        $("#driver_source_group").toggle(sources.length > 1);
    }).always(function ()
    {
        if (typeof (callback) === 'function') callback();
    });
}

function setDriverSourceSelector(source)
{
    var select = $("#driver_source");
    if (select.find("option").filter(function () { return $(this).val() === source; }).length === 0)
    {
        // The profile's source is not installed: the server runs it from the system drivers
        select.append($("<option>").val(source).text(source + " (not installed)"));
        $("#driver_source_group").show();
    }
    select.val(source);
}

// Fill the driver list with the drivers of every source. Drivers that only
// another source has carry a [source] tag in their label.
function loadDrivers(source, callback)
{
    $.getJSON("api/drivers?merged=true&source=" + encodeURIComponent(source), function (drivers)
    {
        var families = {};
        $.each(drivers, function (i, driver)
        {
            if (!families[driver.family])
                families[driver.family] = [];
            families[driver.family].push(driver);
        });

        var list = $("#drivers_list");
        list.empty();
        $.each(Object.keys(families).sort(), function (i, family)
        {
            var group = $("<optgroup>").attr("label", family);
            $.each(families[family], function (j, driver)
            {
                group.append($("<option>")
                    .val(driver.label)
                    .text(driver.label)
                    .attr("data-tokens", driver.label)
                    .attr("data-base", parseLabel(driver.label, source).base)
                    .attr("data-source", driver.driver_source || source));
            });
            list.append(group);
        });
        list.selectpicker('refresh');
    }).always(function ()
    {
        if (typeof (callback) === 'function') callback();
    });
}

// Select a driver. A driver tagged with a source (keepSource) is selected from
// that source, even if the main source has it too: the list then gets an entry
// for it. Other drivers are selected from the main source when it has them.
function selectDriver(base, source, keepSource)
{
    var options = $("#drivers_list option").filter(function ()
    {
        return $(this).attr("data-base") === base;
    });
    var wanted = keepSource ? source : driverSource;
    var exact = options.filter(function ()
    {
        return $(this).attr("data-source") === wanted;
    });
    if (exact.length === 0 && keepSource && options.length)
    {
        var label = base + " [" + source + "]";
        exact = $("<option>").val(label).text(label)
            .attr("data-tokens", label).attr("data-base", base).attr("data-source", source);
        options.first().after(exact);
    }
    (exact.length ? exact : options).first().prop('selected', true);
}

function loadCurrentProfileDrivers()
{
    clearDriverSelection();

    var name = $("#profiles option:selected").text();

    loadProfileData(function (info)
    {
        driverSource = info.driver_source || "system";
        setDriverSourceSelector(driverSource);

        loadDrivers(driverSource, function ()
        {
            $.getJSON(encodeURI("api/profiles/" + name + "/labels") + "?raw=true", function (drivers)
            {
                $.each(drivers, function (i, driver)
                {
                    var label = parseLabel(driver.label, driverSource);
                    selectDriver(label.base, label.source, label.source !== driverSource);
                });

                $("#drivers_list").selectpicker('refresh');
            });
        });
    });

    var url = encodeURI("api/profiles/" + name + "/remote");

    $.getJSON(url, function (data)
    {
        if (data && data.drivers !== undefined)
        {
            $("#remote_drivers").val(data.drivers);
        }
        else
        {
            $("#remote_drivers").val("");
        }
    });
}

function loadProfileData(callback)
{
    var name = $("#profiles option:selected").text();
    var url = encodeURI("api/profiles/" + name);

    $.getJSON(url, function (info)
    {
        if (info.autostart == 1)
            $("#profile_auto_start").prop("checked", true);
        else
            $("#profile_auto_start").prop("checked", false);

        if (info.autoconnect == 1)
            $("#profile_auto_connect").prop("checked", true);
        else
            $("#profile_auto_connect").prop("checked", false);

        $("#profile_port").val(info.port);

        if (typeof (callback) === 'function') callback(info);
    }).fail(function ()
    {
        // A new profile that is not saved yet
        if (typeof (callback) === 'function') callback({});
    });
}

// Switching the driver source keeps the selected drivers: each one is selected
// again from the same source, or from the new source if that is the only one
// that has it.
function onDriverSourceChange()
{
    var name = $("#profiles option:selected").text();
    var selected = [];
    $("#drivers_list :selected").each(function ()
    {
        selected.push({
            base: $(this).attr("data-base"),
            source: $(this).attr("data-source"),
            tagged: SOURCE_TAG_RE.test($(this).val())
        });
    });

    driverSource = $("#driver_source").val();
    saveProfileInfo(function ()
    {
        loadDrivers(driverSource, function ()
        {
            $.each(selected, function (i, driver)
            {
                selectDriver(driver.base, driver.source, driver.tagged);
            });
            $("#drivers_list").selectpicker('refresh');
            saveProfileDrivers(name, true);
        });
    });
}

function clearDriverSelection()
{
    $("#drivers_list option").prop('selected', false);
    $("#drivers_list").selectpicker('refresh');
    // Uncheck Auto Start
    $("#profile_auto").prop("checked", false);
    $("#profile_port").val("7624");
}

function addNewProfile()
{
    var profile_name = $("#new_profile_name").val();
    if (profile_name)
    {
        //console.log("profile is " + profile_name);
        $("#profiles").append("<option id='" + profile_name + "' selected>" + profile_name + "</option>");

        clearDriverSelection();

        $("#notify_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Profile ' + profile_name + ' created. Select the profile drivers and then save the profile.</div>');
    }
}

function removeProfile()
{
    //console.log("in delete profile");
    var name = $("#profiles option:selected").text();
    var url = "api/profiles/" + name;

    console.log(url);

    if ($("#profiles option").size() == 1)
    {
        $("#notify_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Cannot delete default profile.</div>');
        return;
    }

    $.ajax({
        type: 'DELETE',
        url: encodeURI(url),
        success: function ()
        {
            //console.log("delete profile " + name);
            $("#profiles option:selected").remove();
            $("#profiles").selectpicker('refresh');
            loadCurrentProfileDrivers();

            $("#notify_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Profile ' + name + ' deleted.</div>');
        },
        error: function ()
        {
            alert('error delete profile failed');
        }
    });
}

function toggleServer()
{
    var status = $.trim($("#server_command").text());

    if (status == "Start")
    {
        var profile = $("#profiles option:selected").text();
        var url = "api/server/start/" + profile;

        $.ajax({
            type: 'POST',
            url: encodeURI(url),
            success: function ()
            {
                //console.log("INDI Server started!");
                getStatus();
            },
            error: function ()
            {
                alert('Failed to start INDI server.');
            }
        });
    } else
    {
        $.ajax({
            type: 'POST',
            url: "api/server/stop",
            success: function ()
            {
                //console.log("INDI Server stopped!");
                getStatus();
            },
            error: function ()
            {
                alert('Failed to stop INDI server.');
            }
        });
    }
}

function getStatus()
{
    $.getJSON("api/server/status", function (data)
    {
        if (data[0].status == "True")
            getActiveDrivers();
        else
        {
            $("#server_command").html("<span class='glyphicon glyphicon-cog' aria-hidden='true'></span> Start");
            $("#server_notify").html("<p class='alert alert-success'>Server is offline.</p>");
        }

    });
}


function getActiveDrivers()
{
    $.getJSON("api/server/drivers", function (data)
    {
        $("#server_command").html("<span class='glyphicon glyphicon-cog' aria-hidden='true'></span> Stop");
        var msg = "<p class='alert alert-info'>Server is Online.<ul  class=\"list-unstyled\">";
        var counter = 0;
        $.each(data, function (i, field)
        {
            msg += "<li>" + "<button class=\"btn btn-xs\" " +
                "onCLick=\"restartDriver('" + field.label + "')\" data-toggle=\"tooltip\" " +
                "title=\"Restart Driver\">" +
                "<span class=\"glyphicon glyphicon-repeat\" aria-hidden=\"true\"></span></button> " +
                field.label +
                (field.driver_source && $("#driver_source_group").is(":visible") ? " <small>(" + field.driver_source + ")</small>" : "") +
                "</li>";
            counter++;
        });

        msg += "</ul></p>";

        $("#server_notify").html(msg);

        if (counter < $("#drivers_list :selected").size())
        {
            $("#notify_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Not all profile drivers are running. Make sure all devices are powered and connected.</div>');
            return;
        }
    });

}


function restartDriver(label)
{
    $.ajax({
        type: 'POST',
        url: "api/drivers/restart/" + label,
        success: function ()
        {
            getStatus();
            $("#notify_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Restarting driver "' + label + '" succeeded.</div>');
        },
        error: function ()
        {
            alert('Restarting driver "' + label + '" failed!');
        }
    });
}

function rebootSystem()
{
    if (!confirm("Please press OK to confirm remote system Reboot"))
    {
        return;
    }

    $.ajax({
        type: 'POST',
        url: "api/system/reboot",
        success: function ()
        {
            $("#notify_system_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Reboot system succeeded.</div>');
        },
        error: function ()
        {
            alert('Rebooting system failed!');
        }
    });
}

function poweroffSystem()
{
    if (!confirm("Please press OK to confirm remote system Poweroff"))
    {
        return;
    }

    $.ajax({
        type: 'POST',
        url: "api/system/poweroff",
        success: function ()
        {
            $("#notify_system_message").html('<br/><div class="alert alert-success"><a href="#" class="close" data-dismiss="alert" aria-label="close">&times;</a>Poweroff system succeeded.</div>');
        },
        error: function ()
        {
            alert('Poweroff remote system failed!');
        }
    });
}
