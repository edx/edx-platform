describe('JSChannel', function() {
    'use strict';

    var boundFrame, otherFrame, channel, sentId, success, error;

    function makeFrame() {
        var frame = document.createElement('iframe');
        document.body.appendChild(frame);
        return frame;
    }

    // Post `msg` to this window from *inside* `frame`, so that the message
    // event's `source` is the frame's window. Calling
    // frame.contentWindow.parent.postMessage() from the spec would make the
    // spec's own window the source instead.
    function postFrom(frame, msg) {
        var doc = frame.contentDocument,
            script = doc.createElement('script');
        script.text = 'parent.postMessage(' + JSON.stringify(JSON.stringify(msg)) + ', "*");';
        doc.documentElement.appendChild(script);
    }

    beforeEach(function(done) {
        boundFrame = makeFrame();
        otherFrame = makeFrame();
        sentId = undefined;
        success = jasmine.createSpy('success');
        error = jasmine.createSpy('error');

        // Same settings JSInput uses in sop="false" mode.
        channel = Channel.build({
            window: boundFrame.contentWindow,
            origin: '*',
            scope: 'JSInput',
            postMessageObserver: function(origin, msg) {
                if (msg.method === 'JSInput::getGrade') { sentId = msg.id; }
            }
        });
        channel.call({method: 'getGrade', params: '', success: success, error: error});

        // Answer the channel's ready handshake from the bound frame, which
        // flushes the queued getGrade request and reveals its transaction id.
        postFrom(boundFrame, {method: 'JSInput::__ready', params: 'pong'});
        jasmine.waitUntil(function() { return sentId !== undefined; }).then(done);
    });

    afterEach(function() {
        channel.destroy();
        $(boundFrame).remove();
        $(otherFrame).remove();
    });

    function waitForReply() {
        return jasmine.waitUntil(function() {
            return success.calls.any() || error.calls.any();
        });
    }

    it('delivers a reply from the bound window', function(done) {
        postFrom(boundFrame, {id: sentId, result: 'real'});
        waitForReply().then(function() {
            expect(success).toHaveBeenCalledWith('real');
            expect(error).not.toHaveBeenCalled();
        }).always(done);
    });

    // Messages are dispatched in the order they are posted, so the forged
    // message is handled first. If it were accepted it would complete the
    // transaction and the real reply would then be dropped.
    it('ignores a forged reply from another window', function(done) {
        postFrom(otherFrame, {id: sentId, result: 'forged'});
        postFrom(boundFrame, {id: sentId, result: 'real'});
        waitForReply().then(function() {
            expect(success.calls.count()).toEqual(1);
            expect(success).toHaveBeenCalledWith('real');
            expect(error).not.toHaveBeenCalled();
        }).always(done);
    });

    it('ignores a forged error from another window', function(done) {
        postFrom(otherFrame, {id: sentId, error: 'forged_error', message: 'forged'});
        postFrom(boundFrame, {id: sentId, result: 'real'});
        waitForReply().then(function() {
            expect(error).not.toHaveBeenCalled();
            expect(success).toHaveBeenCalledWith('real');
        }).always(done);
    });
});
